"""LangGraph orchestration and durable human review for Track A."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from threading import RLock
from uuid import uuid4

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from agents.cicd_agent import CicdAgent, cicd_node, deploy_node, merge_node
from agents.code_agent import CodeAgent, code_node
from agents.plan_agent import PlanAgent
from shared.config import Settings, get_settings
from shared.interfaces import CicdAgentProtocol, CodeAgentProtocol, PlanAgentProtocol
from shared.memory import SharedMemoryClient, StreamEvent, StreamEventType
from shared.schemas import (
    AgentOpsState,
    DeploymentArtifact,
    GateDecision,
    GateType,
    IncidentReport,
    PlanArtifact,
    PullRequestArtifact,
    WorkflowStatus,
    initial_state,
)

from .activity import AgentActivity
from .persistence import SQLitePersistence, reject_secrets, validate_state
from .writeback import EVENT_STREAM, WriteBackWorker

GATE_LABELS: dict[GateType, str] = {
    GateType.CLARIFICATION: "clarification",
    GateType.GATE_1_PLAN: "plan_approval",
    GateType.GATE_2_MERGE: "pr_merge_approval",
    GateType.GATE_3_DEPLOY: "deployment_approval",
}


class StandaloneDelivery:
    """An offline implementation of the delivery interfaces."""

    def run_coding(self, state: AgentOpsState) -> PullRequestArtifact:
        return PullRequestArtifact(
            branch_name=f"demo/{state['thread_id']}",
            diff_summary="Standalone demonstration change",
        )

    def run_validation(self, state: AgentOpsState) -> PullRequestArtifact:
        return _pull_request(state).model_copy(update={"ci_status": "passed"})

    def run_deployment(self, state: AgentOpsState) -> DeploymentArtifact:
        return DeploymentArtifact(
            image_tag=f"demo:{state['thread_id']}", container_status="simulated"
        )


def _pull_request(state: AgentOpsState) -> PullRequestArtifact:
    artifact = state.get("pull_request")
    if artifact is None:
        raise ValueError("workflow has no pull request")
    return PullRequestArtifact.model_validate(artifact)


def _artifact_id(state: AgentOpsState) -> str:
    pr = _pull_request(state)
    content = f"{state['retry_count']}:{pr.model_dump_json()}"
    return hashlib.sha256(content.encode()).hexdigest()


class Workflow:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        planner: PlanAgentProtocol | None = None,
        coder: CodeAgentProtocol | None = None,
        cicd: CicdAgentProtocol | None = None,
        merge: Callable[[AgentOpsState], None] | None = None,
        monitor: Callable[[AgentOpsState], IncidentReport | None] | None = None,
        max_retries: int = 3,
    ) -> None:
        settings = settings or get_settings()
        if not settings.is_standalone and any(
            adapter is None for adapter in (coder, cicd, merge, monitor)
        ):
            raise ValueError("integrated mode requires injected delivery and monitoring adapters")

        self.activity = AgentActivity(settings)
        self.settings = settings
        self.max_retries = max(1, int(max_retries))
        self.store = SQLitePersistence(settings.sqlite_db_path)
        self.memory = SharedMemoryClient(settings=settings)
        self.worker = WriteBackWorker(self.memory, self.store)
        self.planner = planner or PlanAgent(settings=settings, memory=self.memory)
        self._custom_coder = coder is not None
        self._custom_cicd = cicd is not None
        use_dry_run = settings.is_standalone and not bool(settings.github_token.strip())
        self.coder = coder or CodeAgent(settings=settings, dry_run=use_dry_run)
        self.cicd = cicd or CicdAgent(settings=settings, dry_run=use_dry_run)
        self.merge = merge
        self.monitor = monitor
        self.lock = RLock()
        self.connection = sqlite3.connect(settings.sqlite_db_path, check_same_thread=False)
        serializer = JsonPlusSerializer(
            allowed_msgpack_modules=[
                ("shared.schemas", "GateType"),
                ("shared.schemas", "WorkflowStatus"),
            ],
        )
        self.graph = self._build_graph(SqliteSaver(self.connection, serde=serializer))

    def close(self) -> None:
        self.connection.close()
        self.memory.close()

    def _emit(
        self, state: AgentOpsState, event_type: StreamEventType, source: str, **payload: object
    ) -> None:
        reject_secrets(payload)
        self.memory.publish_event(
            EVENT_STREAM,
            StreamEvent(
                event_type=event_type, run_id=state["thread_id"], source_agent=source,
                payload=payload,
            ),
        )

    def _plan(self, state: AgentOpsState) -> AgentOpsState:
        args = (
            state["requirement"], state["source_type"],
            state["clarifications"], state["review_comments"],
        )
        if isinstance(self.planner, PlanAgent):
            previous = state.get("plan")
            plan = self.planner.plan(
                *args, run_id=state["thread_id"], sync_jira=False,
                previous=None if previous is None else PlanArtifact.model_validate(previous),
            )
        else:
            plan = self.planner.generate_plan(*args)
        reject_secrets(plan.model_dump(mode="json"))
        self.memory.set_context(
            state["thread_id"], "plan", "artifact", plan.model_dump(mode="json"), actor="plan"
        )
        self._emit(state, StreamEventType.PLAN_CREATED, "plan", ambiguous=plan.needs_clarification)
        return {
            "plan": plan.model_dump(mode="json"),
            "status": WorkflowStatus.CLARIFYING if plan.needs_clarification
            else WorkflowStatus.WAITING_GATE_1,
            "current_gate": GateType.CLARIFICATION if plan.needs_clarification
            else GateType.GATE_1_PLAN,
        }

    def _clarify(self, state: AgentOpsState) -> AgentOpsState:
        plan = PlanArtifact.model_validate(state["plan"])
        answer = interrupt({"questions": plan.clarifying_questions})
        prior = state["clarifications"]
        return {"clarifications": "\n".join(filter(None, (prior, answer["answer"])))}

    def _review(
        self, state: AgentOpsState, gate: GateType, artifact: str, detail: object
    ) -> GateDecision:
        response = interrupt({
            "gate": gate.value,
            "active_gate": GATE_LABELS[gate],
            "detail": detail,
        })
        decision = GateDecision(
            thread_id=state["thread_id"], gate=gate,
            approved=response["approved"], review_comments=response["comments"],
        )
        self.store.record_decision(decision, artifact)
        self._emit(
            state, StreamEventType.GATE_DECIDED, "human", gate=gate.value,
            approved=decision.approved,
        )
        return decision

    def _gate1(self, state: AgentOpsState) -> AgentOpsState:
        plan = PlanArtifact.model_validate(state["plan"])
        decision = self._review(state, GateType.GATE_1_PLAN, "plan", plan.model_dump(mode="json"))
        event = (
            StreamEventType.PLAN_APPROVED if decision.approved else StreamEventType.PLAN_REJECTED
        )
        self._emit(state, event, "human")
        return self._review_update(state, decision, WorkflowStatus.CODING)

    def _sync_approved_plan(self, state: AgentOpsState) -> AgentOpsState:
        if not isinstance(self.planner, PlanAgent):
            return {}
        plan = self.planner.sync_jira(PlanArtifact.model_validate(state["plan"]))
        record = plan.model_dump(mode="json")
        reject_secrets(record)
        self.memory.set_context(state["thread_id"], "plan", "artifact", record, actor="plan")
        return {"plan": record}

    @staticmethod
    def _review_update(
        state: AgentOpsState, decision: GateDecision, approved_status: WorkflowStatus
    ) -> AgentOpsState:
        return {
            "review_comments": decision.review_comments,
            "status": approved_status if decision.approved else WorkflowStatus.REJECTED,
            "current_gate": None,
            "retry_count": state["retry_count"] + int(not decision.approved),
        }

    def _default_dry_run(self) -> bool:
        return self.settings.is_standalone and not bool(self.settings.github_token.strip())

    def _code(self, state: AgentOpsState) -> AgentOpsState:
        state_dry_run = bool(state.get("dry_run", self._default_dry_run()))
        if (
            self._custom_coder
            or "run_coding" in self.coder.__dict__
            or (getattr(self.coder, "_llm", None) is not None and not state_dry_run)
        ):
            pr = self.coder.run_coding(validate_state(state))
        else:
            node_input = {
                **state,
                "dry_run": state_dry_run,
            }
            result = code_node(node_input)
            pr = PullRequestArtifact.model_validate(result["pr_artifact"])
        record = pr.model_dump(mode="json")
        reject_secrets(record)
        self._emit(state, StreamEventType.CODE_PR_READY, "code", branch=pr.branch_name)
        return {
            "pr_artifact": record,
            "pull_request": record,
            "status": WorkflowStatus.VALIDATING,
        }

    def _validate(self, state: AgentOpsState) -> AgentOpsState:
        retry_count = int(state.get("retry_count", 0) or 0)
        if self._custom_cicd or "run_validation" in self.cicd.__dict__:
            pr = self.cicd.run_validation(validate_state(state))
            if pr.ci_status.casefold() == "failed":
                retry_count += 1
        else:
            node_input = {
                **state,
                "dry_run": state.get("dry_run", self._default_dry_run()),
            }
            result = cicd_node(node_input)
            pr = PullRequestArtifact.model_validate(result["pr_artifact"])
            if "retry_count" in result:
                retry_count = int(result["retry_count"])
        record = pr.model_dump(mode="json")
        reject_secrets(record)
        ci_status = pr.ci_status.casefold()
        passed = ci_status in {"passed", "success"}
        kind = StreamEventType.CICD_BUILD_PASSED if passed else StreamEventType.CICD_BUILD_FAILED
        self._emit(state, kind, "cicd", ci_status=pr.ci_status)
        if passed:
            return {
                "pr_artifact": record,
                "pull_request": record,
                "status": WorkflowStatus.WAITING_GATE_2,
                "current_gate": GateType.GATE_2_MERGE,
                "error": None,
            }
        if ci_status == "failed" and retry_count < self.max_retries:
            return {
                "pr_artifact": record,
                "pull_request": record,
                "retry_count": retry_count,
                "status": WorkflowStatus.CODING,
                "current_gate": None,
                "error": f"CI validation failed (retry {retry_count}/{self.max_retries})",
            }
        if ci_status == "failed":
            return {
                "pr_artifact": record,
                "pull_request": record,
                "retry_count": retry_count,
                "status": WorkflowStatus.WAITING_GATE_2,
                "current_gate": GateType.GATE_2_MERGE,
                "error": (
                    f"CI failed after {self.max_retries} attempt(s); "
                    "human PR merge approval required."
                ),
            }
        return {
            "pr_artifact": record,
            "pull_request": record,
            "retry_count": retry_count,
            "status": WorkflowStatus.FAILED,
            "current_gate": None,
            "error": "CI validation did not pass",
        }

    def _route_after_validate(self, state: AgentOpsState) -> str:
        raw_pr = state.get("pr_artifact") or state.get("pull_request")
        if isinstance(raw_pr, PullRequestArtifact):
            ci_status = raw_pr.ci_status.casefold()
        elif isinstance(raw_pr, dict):
            ci_status = str(raw_pr.get("ci_status", "")).casefold()
        else:
            ci_status = ""
        retry_count = int(state.get("retry_count", 0) or 0)
        if ci_status in {"passed", "success"}:
            return "merge_review"
        if ci_status == "failed" and retry_count < self.max_retries:
            return "code"
        if ci_status == "failed":
            return "merge_review"
        return END

    @staticmethod
    def _route_after_merge_review(state: AgentOpsState) -> str:
        if state.get("status") == WorkflowStatus.REJECTED:
            comments = str(state.get("review_comments", "") or "").strip()
            return "code" if comments else END
        return "merge"

    def _gate2(self, state: AgentOpsState) -> AgentOpsState:
        decision = self._review(
            state, GateType.GATE_2_MERGE, _artifact_id(state),
            _pull_request(state).model_dump(mode="json"),
        )
        return self._review_update(state, decision, WorkflowStatus.WAITING_GATE_3)

    def _merge(self, state: AgentOpsState) -> AgentOpsState:
        self.store.require_merge_approval(state["thread_id"], _artifact_id(state))
        if self.merge is not None:
            self.merge(validate_state(state))
            return {
                "status": WorkflowStatus.WAITING_GATE_3,
                "current_gate": GateType.GATE_3_DEPLOY,
            }
        node_input = {
            **state,
            "dry_run": state.get("dry_run", self._default_dry_run()),
        }
        result = merge_node(node_input)
        record = PullRequestArtifact.model_validate(
            result["pr_artifact"]
        ).model_dump(mode="json")
        reject_secrets(record)
        return {
            "pr_artifact": record,
            "pull_request": record,
            "status": WorkflowStatus.WAITING_GATE_3,
            "current_gate": GateType.GATE_3_DEPLOY,
        }

    def _gate3(self, state: AgentOpsState) -> AgentOpsState:
        decision = self._review(
            state, GateType.GATE_3_DEPLOY, _artifact_id(state),
            _pull_request(state).model_dump(mode="json"),
        )
        return self._review_update(state, decision, WorkflowStatus.DEPLOYING)

    def _deploy(self, state: AgentOpsState) -> AgentOpsState:
        self.store.require_deploy_approval(state["thread_id"], _artifact_id(state))
        if self._custom_cicd or "run_deployment" in self.cicd.__dict__:
            deployment = self.cicd.run_deployment(validate_state(state)).model_dump(mode="json")
        else:
            node_input = {
                **state,
                "dry_run": state.get("dry_run", self._default_dry_run()),
            }
            result = deploy_node(node_input)
            deployment = DeploymentArtifact.model_validate(
                result["deployment"]
            ).model_dump(mode="json")
        reject_secrets(deployment)
        return {"deployment": deployment}

    def _monitor(self, state: AgentOpsState) -> AgentOpsState:
        incident = self.monitor(validate_state(state)) if self.monitor else None
        if incident:
            self._emit(
                state, StreamEventType.INCIDENT_DETECTED, "monitor",
                incident=incident.model_dump(mode="json"),
            )
        return {
            "incident": incident.model_dump(mode="json") if incident else None,
            "status": WorkflowStatus.COMPLETED,
        }


    def _trace(self, node, agent, operation, fields, reason):
        def run(state: AgentOpsState) -> AgentOpsState:
            request = {field: state.get(field) for field in fields}
            entry = self.activity.start(agent, operation, state["thread_id"], request)
            try:
                response = node(state)
            except Exception as exc:
                self.activity.finish(
                    entry, {"error_type": type(exc).__name__},
                    "The operation raised an error. Check service status and run details.",
                    "failed",
                )
                raise
            detail = reason(response) if callable(reason) else reason
            failed = response.get("status") == WorkflowStatus.FAILED
            self.activity.finish(entry, response, detail, "failed" if failed else "completed")
            return response
        return run

    def _agent_nodes(self):
        return (
            ("plan_work", self._trace(
                self._plan, "plan", "Draft plan",
                ("requirement", "source_type", "clarifications", "review_comments"),
                lambda result: "Waiting for answers to the plan's clarification questions."
                if result["status"] == WorkflowStatus.CLARIFYING
                else "Plan prepared. Human approval is required before coding.",
            )),
            ("plan_jira", self._trace(
                self._sync_approved_plan, "plan", "Sync approved plan to Jira", ("plan",),
                lambda result: "Jira keys recorded for the approved plan."
                if "plan" in result else "The injected planner manages its own Jira integration.",
            )),
            ("code", self._trace(
                self._code, "code", "Prepare change", ("plan", "review_comments", "repo_url"),
                "Standalone delivery generated a demo change."
                if isinstance(self.coder, StandaloneDelivery)
                else "Code agent returned a pull request artifact for validation.",
            )),
            ("validate", self._trace(
                self._validate, "cicd", "Validate change", ("pr_artifact", "pull_request"),
                lambda result: "CI validation failed. Retrying code generation."
                if result["status"] == WorkflowStatus.CODING
                else "CI failed after max retries. Escalated for human PR merge approval."
                if result["status"] == WorkflowStatus.WAITING_GATE_2 and result.get("error")
                else "CI validation failed. The workflow stops here."
                if result["status"] == WorkflowStatus.FAILED
                else "Standalone delivery simulated a passing build."
                if isinstance(self.cicd, StandaloneDelivery)
                else "CI passed. Human approval is required before merging.",
            )),
            ("merge", self._trace(
                self._merge, "code", "Merge change", ("pr_artifact", "pull_request"),
                "Merge approval recorded. The merge operation is simulated."
                if self.merge is None and self.settings.is_standalone
                else "Merge node completed after human approval.",
            )),
            ("deploy", self._trace(
                self._deploy, "cicd", "Deploy change", ("pull_request",),
                "Deployment approved. Standalone delivery returned a simulated deployment."
                if isinstance(self.cicd, StandaloneDelivery)
                else "The deployment adapter completed after human approval.",
            )),
            ("monitor", self._trace(
                self._monitor, "monitor", "Check deployment", ("deployment",),
                lambda result: "The workflow has no monitoring adapter. Telemetry was skipped."
                if self.monitor is None else "The monitoring adapter returned an incident."
                if result["incident"] else "The monitoring adapter reported no incident.",
            )),
        )

    def _build_graph(self, saver: SqliteSaver):
        graph = StateGraph(AgentOpsState)
        for name, node in (
            *self._agent_nodes(), ("clarify", self._clarify), ("plan_review", self._gate1),
            ("merge_review", self._gate2), ("deploy_review", self._gate3),
        ):
            graph.add_node(name, node)
        graph.add_edge(START, "plan_work")
        graph.add_conditional_edges(
            "plan_work", lambda s: "clarify" if s["current_gate"] == GateType.CLARIFICATION
            else "plan_review", ["clarify", "plan_review"],
        )
        graph.add_edge("clarify", "plan_work")
        graph.add_conditional_edges(
            "plan_review", lambda s: "plan_jira" if s["status"] == WorkflowStatus.CODING
            else "plan_work", ["plan_jira", "plan_work"],
        )
        graph.add_edge("plan_jira", "code")
        graph.add_edge("code", "validate")
        graph.add_conditional_edges(
            "validate",
            self._route_after_validate,
            ["code", "merge_review", END],
        )
        graph.add_conditional_edges(
            "merge_review",
            self._route_after_merge_review,
            ["code", "merge", END],
        )
        graph.add_edge("merge", "deploy_review")
        graph.add_conditional_edges(
            "deploy_review", lambda s: END if s["status"] == WorkflowStatus.REJECTED
            else "deploy", [END, "deploy"],
        )
        graph.add_edge("deploy", "monitor")
        graph.add_edge("monitor", END)
        return graph.compile(checkpointer=saver)

    @staticmethod
    def _config(run_id: str) -> dict:
        return {"configurable": {"thread_id": run_id}}

    def start(
        self,
        requirement: str,
        source_type: str = "feature",
        repo_url: str = "",
        dry_run: bool | None = None,
    ) -> dict:
        requirement = requirement.strip()
        if not requirement:
            raise ValueError("requirement cannot be empty")
        reject_secrets(requirement)
        repo_url = (repo_url or "").strip()
        if repo_url:
            reject_secrets(repo_url)
        resolved_dry_run = self._default_dry_run() if dry_run is None else bool(dry_run)
        run_id = uuid4().hex
        with self.lock:
            state = initial_state(
                run_id,
                requirement,
                source_type,
                repo_url=repo_url,
                dry_run=resolved_dry_run,
            )
            self.graph.invoke(state, self._config(run_id))
            return self._sync(run_id)

    def get(self, run_id: str) -> dict:
        with self.lock:
            snapshot = self.graph.get_state(self._config(run_id))
            if not snapshot.values:
                raise KeyError(run_id)
            pending = next(
                (item for task in snapshot.tasks for item in task.interrupts), None
            )
            active_gate: str | None = None
            if pending is not None:
                active_gate = pending.value.get("active_gate")
                if not active_gate and "questions" in pending.value:
                    active_gate = GATE_LABELS[GateType.CLARIFICATION]
                elif not active_gate and pending.value.get("gate"):
                    active_gate = GATE_LABELS.get(GateType(pending.value["gate"]))
            return {
                **snapshot.values,
                "active_gate": active_gate,
                "pending": {**pending.value, "id": pending.id} if pending else None,
                "can_retry_planning": pending is None and any(
                    task.name == "plan_work"
                    and str(task.error).startswith(("LLMError(", "StructuredOutputError("))
                    for task in snapshot.tasks
                ),
            }

    def list(self) -> list[dict]:
        with self.lock:
            return [self.get(state["thread_id"]) for state in self.store.list_runs()]

    def clear_database(self) -> None:
        with self.lock, self.worker.lock:
            for _ in range(100):
                if self.worker.flush_once(count=100) == 0:
                    self.store.clear_workflows()
                    self.activity.clear()
                    return
            raise RuntimeError("The event queue is busy. Wait for it to drain and try again.")

    def _sync(self, run_id: str) -> dict:
        result = self.get(run_id)
        self.store.save_run(validate_state(result))
        return result

    def retry_planning(self, run_id: str) -> dict:
        with self.lock:
            if not self.get(run_id)["can_retry_planning"]:
                raise ValueError("this run has no failed planning step to retry")
            self.graph.invoke(None, self._config(run_id))
            return self._sync(run_id)

    def resume(self, run_id: str, pending_id: str, response: dict) -> dict:
        reject_secrets(response)
        with self.lock:
            current = self.get(run_id)
            pending = current["pending"]
            if pending is None or pending["id"] != pending_id:
                raise ValueError("the selected review is no longer pending")
            if "questions" in pending:
                answer = response.get("answer")
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("a clarification answer is required")
            elif type(response.get("approved")) is not bool:
                raise ValueError("an approve or reject decision is required")
            if (
                pending.get("gate") == GateType.GATE_1_PLAN.value
                and response.get("approved")
                and str(response.get("comments") or "").strip()
            ):
                raise ValueError("Submit your changes for rework before approving the plan.")
            self.graph.invoke(Command(resume=response), self._config(run_id))
            return self._sync(run_id)


