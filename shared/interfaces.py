"""Structural interfaces that decouple Track A from Tracks B and C.

Track A (orchestration, planning, HITL governance) must never
``import track_b`` or ``import track_c``. It only ever depends on these
:class:`typing.Protocol` definitions, which are satisfied structurally by
whatever object is injected at runtime:

* ``standalone`` mode  -> Marked stubs / fakes that return canned artifacts.
* ``integrated`` mode  -> Real adapters living in Tracks B and C.

Because ``Protocol`` is structural, an implementation does not need to import
this module or inherit from anything; it just needs matching method names.
The protocols are ``runtime_checkable`` so the orchestrator can assert the
wiring at startup instead of failing halfway through a deployment.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .schemas import (
    AgentOpsState,
    DeploymentArtifact,
    PlanArtifact,
    PullRequestArtifact,
)

__all__ = [
    "CicdAgentProtocol",
    "CodeAgentProtocol",
    "PlanAgentProtocol",
]


@runtime_checkable
class PlanAgentProtocol(Protocol):
    """Requirement -> structured plan (Track A owns the implementation)."""

    def generate_plan(
        self,
        requirement: str,
        source_type: str = "feature",
        clarifications: str = "",
        review_comments: str = "",
    ) -> PlanArtifact:
        """Turn a raw requirement into a risk-scored :class:`PlanArtifact`.

        ``clarifications`` carries human answers to Gate 1 questions and
        ``review_comments`` carries Gate 1 rejection feedback, so a single
        method serves the first pass and every re-plan loop.
        """
        ...


@runtime_checkable
class CodeAgentProtocol(Protocol):
    """Approved plan -> branch + pull request (Track B)."""

    def run_coding(self, state: AgentOpsState) -> PullRequestArtifact:
        """Implement the approved plan and open a pull request."""
        ...


@runtime_checkable
class CicdAgentProtocol(Protocol):
    """Validation and release, both owned by Track B."""

    def run_validation(self, state: AgentOpsState) -> PullRequestArtifact:
        """Run lint/tests/security scans and return the updated PR artifact."""
        ...

    def run_deployment(self, state: AgentOpsState) -> DeploymentArtifact:
        """Release the validated image and return the deployment artifact."""
        ...
