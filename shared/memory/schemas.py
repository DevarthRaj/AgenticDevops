"""Typed contracts for AgentOps shared memory.

Redis is the fast working memory described in the project spec: run-scoped
context entries plus typed stream events for agent hand-offs. These models are
the only thing agents exchange through memory, so they are validated here
instead of being passed around as raw dictionaries.

Both models carry a ``version`` and a UTC ``updated_at``/``created_at``
timestamp so the write-back worker and the HITL dashboard can reason about
staleness and ordering without inspecting Redis internals.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ContextEntry",
    "StreamEvent",
    "StreamEventType",
    "StreamMessage",
    "utc_now",
]


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string.

    Timezone-aware on purpose: comparing naive timestamps across three
    laptops is a bug waiting to happen.
    """
    return datetime.now(timezone.utc).isoformat()


class MemoryModel(BaseModel):
    """Base model for shared-memory contracts.

    ``extra="ignore"`` mirrors :class:`shared.schemas.AgentOpsModel` so a newer
    producer adding a field never breaks an older consumer mid-integration.
    """

    model_config = ConfigDict(
        extra="ignore",
        str_strip_whitespace=True,
        use_enum_values=False,
    )


class ContextEntry(MemoryModel):
    """One small, workflow-scoped fact stored in Redis working memory.

    ``value`` is a JSON-compatible dictionary (task status, test results,
    artifact links, approved plan summaries). Secrets never belong here; see
    :func:`shared.memory.store.SharedMemoryClient.set_context`.
    """

    run_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    key: str = Field(min_length=1)
    value: dict[str, Any] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    updated_at: str = Field(default_factory=utc_now)


class StreamEventType(str, Enum):
    """Agent hand-off events published to Redis Streams."""

    PLAN_CREATED = "plan.created"
    PLAN_APPROVED = "plan.approved"
    PLAN_REJECTED = "plan.rejected"
    CODE_PR_READY = "code.pr_ready"
    CICD_BUILD_PASSED = "cicd.build_passed"
    CICD_BUILD_FAILED = "cicd.build_failed"
    GATE_DECIDED = "gate.decided"
    INCIDENT_DETECTED = "incident.detected"


class StreamEvent(MemoryModel):
    """A typed event that moves work from one agent to the next.

    ``event_id`` travels unchanged through retries and write-back, which is
    what makes the SQLite side of the pipeline idempotent.
    """

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    event_type: StreamEventType
    run_id: str = Field(min_length=1)
    source_agent: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    created_at: str = Field(default_factory=utc_now)


class StreamMessage(MemoryModel):
    """A stream event together with the Redis message id needed to ``XACK``.

    ``read_events`` cannot return bare :class:`StreamEvent` objects: the write
    of the durable record and the acknowledgement are separate steps, and the
    acknowledgement needs the transport-level id.
    """

    message_id: str = Field(min_length=1)
    event: StreamEvent
