"""Shared data contracts between every AgentOps track.

These models are the *only* thing Tracks A, B and C agree on. Track A writes
``PlanArtifact`` and consumes ``PullRequestArtifact`` / ``DeploymentArtifact`` /
``IncidentReport``; the implementations behind them live in other tracks and
are never imported here (see :mod:`shared.interfaces`).

``AgentOpsState`` is the LangGraph state object that flows through the
orchestrator's Plan -> Code -> Validate -> Deploy -> Monitor graph.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, TypedDict

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "TERMINAL_STATUSES",
    "AgentOpsState",
    "DeploymentArtifact",
    "GateDecision",
    "GateType",
    "IncidentReport",
    "PlanArtifact",
    "PullRequestArtifact",
    "RiskLevel",
    "UserStory",
    "WorkflowStatus",
    "initial_state",
]


class RiskLevel(str, Enum):
    """How much human scrutiny an item deserves."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class GateType(str, Enum):
    """Human-in-the-loop checkpoints enforced by the orchestrator."""

    CLARIFICATION = "clarification"
    GATE_1_PLAN = "gate_1_plan"
    GATE_2_MERGE = "gate_2_merge"
    GATE_3_DEPLOY = "gate_3_deploy"


class WorkflowStatus(str, Enum):
    """Lifecycle of a single orchestrated requirement."""

    PLANNING = "planning"
    CLARIFYING = "clarifying"
    WAITING_GATE_1 = "waiting_gate_1"
    CODING = "coding"
    VALIDATING = "validating"
    WAITING_GATE_2 = "waiting_gate_2"
    DEPLOYING = "deploying"
    WAITING_GATE_3 = "waiting_gate_3"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"


TERMINAL_STATUSES: frozenset[WorkflowStatus] = frozenset(
    {WorkflowStatus.COMPLETED, WorkflowStatus.REJECTED, WorkflowStatus.FAILED}
)


class AgentOpsModel(BaseModel):
    """Base model for every cross-track contract.

    ``extra="ignore"`` keeps LLM-generated payloads usable when a model adds an
    unexpected key, while still validating every declared field strictly.
    """

    model_config = ConfigDict(
        extra="ignore",
        str_strip_whitespace=True,
        use_enum_values=False,
    )


class UserStory(AgentOpsModel):
    """One shippable slice of an epic, mirroring a Jira issue."""

    summary: str = Field(min_length=1)
    description: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.LOW
    jira_key: str | None = None


class PlanArtifact(AgentOpsModel):
    """Output of the Plan Agent, approved at Gate 1."""

    epic_title: str = Field(min_length=1)
    jira_issue_key: str | None = None
    is_ambiguous: bool = False
    clarifying_questions: list[str] = Field(default_factory=list)
    implementation_steps: list[str] = Field(default_factory=list)
    user_stories: list[UserStory] = Field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.LOW

    @property
    def needs_clarification(self) -> bool:
        """True when the orchestrator must loop back for human answers."""
        return self.is_ambiguous or bool(self.clarifying_questions)


class PullRequestArtifact(AgentOpsModel):
    """Output of the Code Agent, refreshed by the CI/CD Agent."""

    branch_name: str = Field(min_length=1)
    pr_url: str = ""
    diff_summary: str = ""
    ci_status: str = "unknown"


class DeploymentArtifact(AgentOpsModel):
    """Output of the CI/CD Agent after a successful release."""

    image_tag: str = Field(min_length=1)
    container_status: str = "unknown"
    endpoint_url: str = ""


class IncidentReport(AgentOpsModel):
    """Anomaly raised by the Monitoring Agent back into the orchestrator."""

    alert_name: str = Field(min_length=1)
    severity: RiskLevel
    service_name: str = ""
    metric_log_evidence: str = ""
    suggested_remediation: str = ""
    jira_incident_key: str | None = None


class GateDecision(AgentOpsModel):
    """A single human approve/reject action from the HITL dashboard."""

    thread_id: str = Field(min_length=1)
    gate: GateType
    approved: bool
    review_comments: str = ""

    @property
    def is_rejection(self) -> bool:
        return not self.approved


class AgentOpsState(TypedDict, total=False):
    """LangGraph state threaded through the orchestrator graph.

    ``total=False`` is intentional: every LangGraph node returns only the keys
    it changed, and the checkpointer merges them into the full state.
    """

    thread_id: str
    requirement: str
    source_type: str
    clarifications: str
    plan: PlanArtifact | None
    pull_request: PullRequestArtifact | None
    pr_artifact: dict[str, Any] | None
    deployment: DeploymentArtifact | None
    incident: IncidentReport | None
    repo_url: str
    dry_run: bool
    current_gate: GateType | None
    status: WorkflowStatus
    review_comments: str
    retry_count: int
    error: str | None


def initial_state(
    thread_id: str,
    requirement: str,
    source_type: str = "feature",
    *,
    repo_url: str = "",
    dry_run: bool = False,
) -> AgentOpsState:
    """Build the entry state for a new requirement.

    ``thread_id`` doubles as the LangGraph ``thread_id`` so that SQLite
    checkpointing can resume the same run after a human gate.
    """
    return AgentOpsState(
        thread_id=thread_id,
        requirement=requirement,
        source_type=source_type,
        clarifications="",
        plan=None,
        pull_request=None,
        pr_artifact=None,
        deployment=None,
        incident=None,
        repo_url=repo_url,
        dry_run=dry_run,
        current_gate=None,
        status=WorkflowStatus.PLANNING,
        review_comments="",
        retry_count=0,
        error=None,
    )
