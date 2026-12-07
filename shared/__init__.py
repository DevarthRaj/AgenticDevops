"""Shared contracts and utilities for the AgentOps framework.

Import surface intentionally excludes :mod:`shared.llm_client`: schema-only
consumers (Track C's monitoring collector, for example) should not need the
OpenAI SDK. Import it explicitly where inference is required.

    from shared import PlanArtifact, RiskLevel, Settings
    from shared.llm_client import OpenRouterClient
"""

from __future__ import annotations

from .config import AgentOpsMode, Settings, get_settings, settings
from .interfaces import CicdAgentProtocol, CodeAgentProtocol, PlanAgentProtocol
from .schemas import (
    TERMINAL_STATUSES,
    AgentOpsState,
    DeploymentArtifact,
    GateDecision,
    GateType,
    IncidentReport,
    PlanArtifact,
    PullRequestArtifact,
    RiskLevel,
    UserStory,
    WorkflowStatus,
    initial_state,
)

__all__ = [
    "TERMINAL_STATUSES",
    "AgentOpsMode",
    "AgentOpsState",
    "CicdAgentProtocol",
    "CodeAgentProtocol",
    "DeploymentArtifact",
    "GateDecision",
    "GateType",
    "IncidentReport",
    "PlanAgentProtocol",
    "PlanArtifact",
    "PullRequestArtifact",
    "RiskLevel",
    "Settings",
    "UserStory",
    "WorkflowStatus",
    "get_settings",
    "initial_state",
    "settings",
]
