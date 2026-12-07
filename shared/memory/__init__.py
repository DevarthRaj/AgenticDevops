"""Shared memory for AgentOps: Redis working context and typed stream events.

Import surface stays small on purpose:

    from shared.memory import SharedMemoryClient, StreamEvent, StreamEventType

``SharedMemoryClient`` is the entry point agents use; the models are the
cross-track contract. Backends are exported for tests, health checks and
explicit wiring, never to be used directly by agent code.

``shared/__init__.py`` deliberately does not import this package: schema-only
consumers must not need Redis, mirroring the rule already applied to
``shared.llm_client``.
"""

from __future__ import annotations

from .schemas import ContextEntry, StreamEvent, StreamEventType, StreamMessage
from .store import (
    KEY_PREFIX,
    InMemoryBackend,
    MemoryBackend,
    PendingMessage,
    RedisMemoryBackend,
    SharedMemoryClient,
    build_backend,
    context_key,
    context_pattern,
)

__all__ = [
    "KEY_PREFIX",
    "ContextEntry",
    "InMemoryBackend",
    "MemoryBackend",
    "PendingMessage",
    "RedisMemoryBackend",
    "SharedMemoryClient",
    "StreamEvent",
    "StreamEventType",
    "StreamMessage",
    "build_backend",
    "context_key",
    "context_pattern",
]
