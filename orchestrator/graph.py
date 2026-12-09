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

from .persistence import SQLitePersistence, reject_secrets, validate_state
from .writeback import EVENT_STREAM, WriteBackWorker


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
    ) -> None:
        settings = settings or get_settings()
        if not settings.is_standalone and any(
            adapter is None for adapter in (coder, cicd, merge, monitor)
        ):
            raise ValueError("integrated mode requires injected delivery and monitoring adapters")

        self.store = SQLitePersistence(settings.sqlite_db_path)
        self.memory = SharedMemoryClient(settings=settings)
        self.worker = WriteBackWorker(self.memory, self.store)
        self.planner = planner or PlanAgent(settings=settings, memory=self.memory)
        standalone = StandaloneDelivery()
        self.coder = coder or standalone
        self.cicd = cicd or standalone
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
                *args, run_id=state["thread_id"],
                previous=None if previous is None else PlanArtifact.model_validate(previous),
            )
        else:
            plan = self.planner.generate_plan(*args)
        reject_secrets(plan.model_dump(mode="json"))
        self.memory.set_context(
            state["thread_id"], "plan", "artifact", plan.model_dump(mode="json")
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
        response = interrupt({"gate": gate.value, "detail": detail})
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

    def _code(self, state: AgentOpsState) -> AgentOpsState:
        pr = self.coder.run_coding(validate_state(state))
        record = pr.model_dump(mode="json")
        reject_secrets(record)
        self._emit(state, StreamEventType.CODE_PR_READY, "code", branch=pr.branch_name)
        return {"pull_request": record, "status": WorkflowStatus.VALIDATING}

    def _validate(self, state: AgentOpsState) -> AgentOpsState:
        pr = self.cicd.run_validation(validate_state(state))
        record = pr.model_dump(mode="json")
        reject_secrets(record)
        passed = pr.ci_status.casefold() in {"passed", "success"}
        kind = StreamEventType.CICD_BUILD_PASSED if passed else StreamEventType.CICD_BUILD_FAILED
        self._emit(state, kind, "cicd", ci_status=pr.ci_status)
        if not passed:
            return {"pull_request": record, "status": WorkflowStatus.FAILED,
                    "error": "CI validation did not pass"}
        return {
            "pull_request": record, "status": WorkflowStatus.WAITING_GATE_2,
            "current_gate": GateType.GATE_2_MERGE,
        }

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
        return {"current_gate": GateType.GATE_3_DEPLOY}

    def _gate3(self, state: AgentOpsState) -> AgentOpsState:
        decision = self._review(
            state, GateType.GATE_3_DEPLOY, _artifact_id(state),
            _pull_request(state).model_dump(mode="json"),
        )
        return self._review_update(state, decision, WorkflowStatus.DEPLOYING)

    def _deploy(self, state: AgentOpsState) -> AgentOpsState:
        self.store.require_deploy_approval(state["thread_id"], _artifact_id(state))
        deployment = self.cicd.run_deployment(validate_state(state)).model_dump(mode="json")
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

    def _build_graph(self, saver: SqliteSaver):
        graph = StateGraph(AgentOpsState)
        for name, node in (
            ("plan_work", self._plan), ("clarify", self._clarify),
            ("plan_review", self._gate1), ("code", self._code),
            ("validate", self._validate), ("merge_review", self._gate2),
            ("merge", self._merge), ("deploy_review", self._gate3),
            ("deploy", self._deploy), ("monitor", self._monitor),
        ):
            graph.add_node(name, node)
        graph.add_edge(START, "plan_work")
        graph.add_conditional_edges(
            "plan_work", lambda s: "clarify" if s["current_gate"] == GateType.CLARIFICATION
            else "plan_review", ["clarify", "plan_review"],
        )
        graph.add_edge("clarify", "plan_work")
        graph.add_conditional_edges(
            "plan_review", lambda s: "code" if s["status"] == WorkflowStatus.CODING
            else "plan_work", ["code", "plan_work"],
        )
        graph.add_edge("code", "validate")
        graph.add_conditional_edges(
            "validate", lambda s: END if s["status"] == WorkflowStatus.FAILED
            else "merge_review", [END, "merge_review"],
        )
        graph.add_conditional_edges(
            "merge_review", lambda s: "code" if s["status"] == WorkflowStatus.REJECTED
            else "merge", ["code", "merge"],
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

    def start(self, requirement: str, source_type: str = "feature") -> dict:
        requirement = requirement.strip()
        if not requirement:
            raise ValueError("requirement cannot be empty")
        reject_secrets(requirement)
        run_id = uuid4().hex
        with self.lock:
            state = initial_state(run_id, requirement, source_type)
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
            return {
                **snapshot.values,
                "pending": {**pending.value, "id": pending.id} if pending else None,
                "can_retry_planning": pending is None and any(
                    task.name == "plan_work"
                    and str(task.error).startswith(("LLMError(", "StructuredOutputError("))
                    for task in snapshot.tasks
                ),
            }

    def list(self) -> list[dict]:
        return [self.get(state["thread_id"]) for state in self.store.list_runs()]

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
            self.graph.invoke(Command(resume=response), self._config(run_id))
            return self._sync(run_id)


