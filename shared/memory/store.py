"""Shared working memory: key/value context plus typed Redis Streams events.

Two layers, deliberately separated:

* :class:`MemoryBackend` is a tiny structural protocol covering exactly what
  AgentOps needs - key/value reads with a TTL, and consumer-group stream
  publish/read/pending/ack. Two implementations ship with it:
  :class:`RedisMemoryBackend` for integrated runs and :class:`InMemoryBackend`
  so ``standalone`` mode and the whole test suite need no server at all.
* :class:`SharedMemoryClient` is the only object agents should touch. It owns
  key namespacing, TTL policy, typed (de)serialisation and the guardrail that
  stops credentials from leaking into shared context.

Design rules worth preserving:

1. **Working context expires, event streams never do.** :meth:`set` always
   takes a TTL; :meth:`xadd` has no TTL concept at all. A stream may only be
   trimmed by whoever has durably persisted its events.
2. **Secrets are rejected at write time.** Redis is shared by every agent, so
   it must never hold an API key, token, password or secret.
3. **No Redis import at module import time.** The package stays importable on
   a laptop where the server (or even the client library) is absent.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol, runtime_checkable

from shared.config import Settings, get_settings

from .schemas import ContextEntry, StreamEvent, StreamEventType, StreamMessage, utc_now

__all__ = [
    "KEY_PREFIX",
    "InMemoryBackend",
    "MemoryBackend",
    "PendingMessage",
    "RedisMemoryBackend",
    "SharedMemoryClient",
    "build_backend",
    "context_key",
    "context_pattern",
]

logger = logging.getLogger(__name__)

KEY_PREFIX = "agentops"
CONTEXT_SEGMENT = "context"

#: Field names that must never appear in shared context. Matching is against
#: normalised names, so ``jira_api_token`` and ``clientSecret`` are caught.
_SECRET_FIELD_NAMES = frozenset(
    {"api_key", "apikey", "token", "password", "passwd", "secret", "credentials", "private_key"}
)
_SECRET_PREFIXES = (
    "token_",
    "api_key_",
    "apikey_",
    "password_",
    "passwd_",
    "secret_",
    "credential_",
    "private_key_",
)
_SECRET_SUFFIXES = (
    "_token",
    "_api_key",
    "_apikey",
    "_password",
    "_passwd",
    "_secret",
    "_credentials",
    "_private_key",
)

#: ``token=abc123`` / ``password: hunter2`` inside a free-text context value.
_SECRET_ASSIGNMENT = re.compile(r"(?i)\b(api[_-]?key|token|password|passwd|secret)\b\s*[:=]\s*\S+")
_SECRET_VALUE_PATTERNS = (
    re.compile(r"(?i)\bbearer\s+[a-z0-9._\-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

_MAX_SCAN_DEPTH = 10


class PendingMessage(NamedTuple):
    """One unacknowledged stream entry as reported by ``XPENDING``."""

    message_id: str
    consumer: str
    idle_ms: int


@dataclass
class _PendingEntry:
    consumer: str
    delivered_at: float


@dataclass
class _ConsumerGroup:
    delivered: int = 0
    pending: dict[str, _PendingEntry] = field(default_factory=dict)


# --------------------------------------------------------------------- helpers
def context_key(run_id: str, agent_id: str, key: str) -> str:
    """Build ``agentops:run:{run_id}:context:{agent_id}:{key}``."""
    return f"{KEY_PREFIX}:run:{run_id}:{CONTEXT_SEGMENT}:{agent_id}:{key}"


def context_pattern(run_id: str) -> str:
    """Glob matching every context entry of one run."""
    return f"{KEY_PREFIX}:run:{run_id}:{CONTEXT_SEGMENT}:*"


def _require_text(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must be a non-empty string")
    return cleaned


def _require_segment(value: str, label: str) -> str:
    """Validate a key segment; ':' is reserved as the namespace separator."""
    cleaned = _require_text(value, label)
    if ":" in cleaned:
        raise ValueError(f"{label} must not contain ':' because it separates key segments")
    return cleaned


def _normalise_field_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _looks_like_secret_text(value: str) -> bool:
    """True when free text carries a credential, not merely the word "token"."""
    if _SECRET_ASSIGNMENT.search(value):
        return True
    return any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS)


def _is_secret_name(name: str) -> bool:
    normalised = _normalise_field_name(name)
    if not normalised:
        return False
    if normalised in _SECRET_FIELD_NAMES:
        return True
    return normalised.startswith(_SECRET_PREFIXES) or normalised.endswith(_SECRET_SUFFIXES)


def _find_secret(value: Any, path: str = "", depth: int = 0) -> str | None:
    """Return the dotted path of the first secret-looking field, if any.

    Mapping *keys* are matched structurally; free-text strings are matched only
    for assignment/credential patterns so evidence such as "token expired" is
    still allowed.
    """
    if depth > _MAX_SCAN_DEPTH:
        return path or "<value>"
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            name = str(raw_key)
            child = f"{path}.{name}" if path else name
            if _is_secret_name(name):
                return child
            found = _find_secret(item, child, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            found = _find_secret(item, f"{path}[{index}]", depth + 1)
            if found is not None:
                return found
    elif isinstance(value, str) and _looks_like_secret_text(value):
        return path or "<value>"
    return None


# --------------------------------------------------------------------- backend
@runtime_checkable
class MemoryBackend(Protocol):
    """Structural interface implemented by Redis and by the in-memory fake.

    Track B and C never import this module for the protocol; they ship a
    configured :class:`SharedMemoryClient` and stay decoupled.
    """

    def get(self, key: str) -> str | None:
        """Return the stored string, or ``None`` when absent or expired."""
        ...

    def set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        """Store ``value``, expiring it after ``ttl_seconds`` when given."""
        ...

    def delete(self, key: str) -> None:
        """Remove a key if present."""
        ...

    def keys(self, pattern: str) -> list[str]:
        """Return every live key matching a glob pattern."""
        ...

    def ping(self) -> bool:
        """True when the backend is reachable."""
        ...

    def xadd(self, stream: str, fields: dict[str, str]) -> str:
        """Append an entry to a stream and return its message id."""
        ...

    def ensure_group(self, stream: str, group: str) -> bool:
        """Create a consumer group if missing; True when it was created."""
        ...

    def xreadgroup(
        self,
        stream: str,
        group: str,
        consumer: str,
        count: int = 10,
        *,
        replay: bool = False,
    ) -> list[tuple[str, dict[str, str]]]:
        """Deliver up to ``count`` never-delivered entries to ``consumer``."""
        ...

    def xpending(self, stream: str, group: str) -> list[PendingMessage]:
        """Return entries delivered but not yet acknowledged."""
        ...

    def xack(self, stream: str, group: str, message_id: str) -> bool:
        """Acknowledge one entry; True when it was pending."""
        ...

    def close(self) -> None:
        """Release any underlying connection."""
        ...


class InMemoryBackend:
    """Process-local backend used in standalone mode and by the test suite.

    It mirrors the subset of Redis semantics AgentOps relies on: TTLs on
    key/value entries, append-only streams, per-group delivery cursors and a
    pending list. ``time_source`` is injectable so expiry can be tested without
    sleeping.
    """

    def __init__(self, *, time_source: Callable[[], float] = time.monotonic) -> None:
        self._now = time_source
        self._lock = threading.RLock()
        self._values: dict[str, str] = {}
        self._deadlines: dict[str, float] = {}
        self._streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self._groups: dict[tuple[str, str], _ConsumerGroup] = {}
        self._last_stream_ms = 0
        self._last_stream_seq = 0

    # -- key/value
    def get(self, key: str) -> str | None:
        with self._lock:
            deadline = self._deadlines.get(key)
            if deadline is not None and deadline <= self._now():
                self._values.pop(key, None)
                self._deadlines.pop(key, None)
            return self._values.get(key)

    def set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        with self._lock:
            self._values[key] = value
            if ttl_seconds is None:
                self._deadlines.pop(key, None)
            else:
                self._deadlines[key] = self._now() + ttl_seconds

    def delete(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)
            self._deadlines.pop(key, None)

    def keys(self, pattern: str) -> list[str]:
        with self._lock:
            self._purge_expired()
            return sorted(key for key in self._values if fnmatch.fnmatchcase(key, pattern))

    def ping(self) -> bool:
        return True

    # -- streams
    def xadd(self, stream: str, fields: dict[str, str]) -> str:
        with self._lock:
            message_id = self._next_message_id()
            self._streams.setdefault(stream, []).append((message_id, dict(fields)))
            return message_id

    def ensure_group(self, stream: str, group: str) -> bool:
        with self._lock:
            if (stream, group) in self._groups:
                return False
            self._groups[(stream, group)] = _ConsumerGroup()
            return True

    def xreadgroup(
        self,
        stream: str,
        group: str,
        consumer: str,
        count: int = 10,
        *,
        replay: bool = False,
    ) -> list[tuple[str, dict[str, str]]]:
        with self._lock:
            state = self._groups.get((stream, group))
            if state is None:
                raise LookupError(f"consumer group {group!r} does not exist on {stream!r}")
            entries = self._streams.get(stream, [])
            if replay:
                owned = {
                    message_id
                    for message_id, entry in state.pending.items()
                    if entry.consumer == consumer
                }
                return [
                    (message_id, dict(fields))
                    for message_id, fields in entries
                    if message_id in owned
                ][:count]
            delivered: list[tuple[str, dict[str, str]]] = []
            while state.delivered < len(entries) and len(delivered) < count:
                message_id, fields = entries[state.delivered]
                state.delivered += 1
                state.pending[message_id] = _PendingEntry(
                    consumer=consumer, delivered_at=self._now()
                )
                delivered.append((message_id, dict(fields)))
            return delivered

    def xpending(self, stream: str, group: str) -> list[PendingMessage]:
        with self._lock:
            state = self._groups.get((stream, group))
            if state is None:
                raise LookupError(f"consumer group {group!r} does not exist on {stream!r}")
            now = self._now()
            return [
                PendingMessage(
                    message_id=message_id,
                    consumer=entry.consumer,
                    idle_ms=max(0, int((now - entry.delivered_at) * 1000)),
                )
                for message_id, entry in state.pending.items()
            ]

    def xack(self, stream: str, group: str, message_id: str) -> bool:
        with self._lock:
            state = self._groups.get((stream, group))
            if state is None:
                return False
            return state.pending.pop(message_id, None) is not None

    def close(self) -> None:
        with self._lock:
            self._values.clear()
            self._deadlines.clear()
            self._streams.clear()
            self._groups.clear()

    # -- internals
    def _purge_expired(self) -> None:
        now = self._now()
        expired = [key for key, deadline in self._deadlines.items() if deadline <= now]
        for key in expired:
            self._values.pop(key, None)
            self._deadlines.pop(key, None)

    def _next_message_id(self) -> str:
        # Redis stream ids are "<milliseconds>-<sequence>" and must increase.
        milliseconds = max(int(time.time() * 1000), self._last_stream_ms)
        if milliseconds == self._last_stream_ms:
            self._last_stream_seq += 1
        else:
            self._last_stream_ms = milliseconds
            self._last_stream_seq = 0
        return f"{milliseconds}-{self._last_stream_seq}"


class RedisMemoryBackend:
    """Redis-backed implementation of :class:`MemoryBackend`.

    The ``redis`` import is deferred so that importing shared memory never
    requires the package on standalone machines.
    """

    def __init__(
        self,
        url: str,
        *,
        socket_timeout: float = 5.0,
        connect_timeout: float = 2.0,
    ) -> None:
        import redis

        self._redis = redis
        self._client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=socket_timeout,
            socket_connect_timeout=connect_timeout,
        )

    # -- key/value
    def get(self, key: str) -> str | None:
        return self._client.get(key)

    def set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._client.set(key, value, ex=ttl_seconds)

    def delete(self, key: str) -> None:
        self._client.delete(key)

    def keys(self, pattern: str) -> list[str]:
        # SCAN instead of KEYS: the dashboard may hold the server while this runs.
        return sorted(self._client.scan_iter(match=pattern, count=500))

    def ping(self) -> bool:
        return bool(self._client.ping())

    # -- streams
    def xadd(self, stream: str, fields: dict[str, str]) -> str:
        return str(self._client.xadd(stream, fields))

    def ensure_group(self, stream: str, group: str) -> bool:
        try:
            self._client.xgroup_create(stream, group, id="0", mkstream=True)
            return True
        except self._redis.exceptions.ResponseError as exc:
            if "BUSYGROUP" in str(exc):
                return False
            raise

    def xreadgroup(
        self,
        stream: str,
        group: str,
        consumer: str,
        count: int = 10,
        *,
        replay: bool = False,
    ) -> list[tuple[str, dict[str, str]]]:
        cursor = "0" if replay else ">"
        response = self._client.xreadgroup(group, consumer, {stream: cursor}, count=count)
        if not response:
            return []
        _, entries = response[0]
        return [(str(message_id), dict(fields)) for message_id, fields in entries]

    def xpending(self, stream: str, group: str) -> list[PendingMessage]:
        rows = self._client.xpending_range(stream, group, min="-", max="+", count=1000)
        pending: list[PendingMessage] = []
        for row in rows:
            idle = row.get("time_since_delivered", row.get("idle", 0))
            pending.append(
                PendingMessage(
                    message_id=str(row.get("message_id", "")),
                    consumer=str(row.get("consumer", "")),
                    idle_ms=int(idle or 0),
                )
            )
        return pending

    def xack(self, stream: str, group: str, message_id: str) -> bool:
        return bool(self._client.xack(stream, group, message_id))

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()


def build_backend(settings: Settings | None = None) -> MemoryBackend:
    """Pick a backend: Redis when enabled or in integrated mode.

    The fallback is intentional. A demo on a laptop without Docker must still
    run, and offline tests must never depend on a live server. Integrated runs
    that *are* reachable get real Redis; unreachable ones are logged loudly so
    the degradation is visible instead of silent.
    """
    settings = settings or get_settings()
    if settings.is_standalone and not settings.redis_enabled:
        return InMemoryBackend()

    try:
        backend = RedisMemoryBackend(settings.redis_url)
        if backend.ping():
            return backend
        backend.close()
    # Connection, DNS, TLS or missing-client failures all degrade identically.
    except Exception as exc:
        logger.warning(
            "Redis at %s is unreachable (%s); falling back to in-memory shared memory",
            settings.redis_url,
            exc,
        )
        return InMemoryBackend()

    logger.warning(
        "Redis at %s did not answer PING; falling back to in-memory shared memory",
        settings.redis_url,
    )
    return InMemoryBackend()


# ---------------------------------------------------------------------- client
class SharedMemoryClient:
    """Typed façade over a :class:`MemoryBackend`.

    Args:
        backend: Injected storage (tests, health checks, or an explicit Redis
            client). Defaults to :func:`build_backend` for the current settings.
        settings: Injected settings; falls back to the cached global settings.
    """

    def __init__(
        self,
        backend: MemoryBackend | None = None,
        *,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.backend: MemoryBackend = (
            backend if backend is not None else build_backend(self.settings)
        )
        self.ttl_seconds = self.settings.memory_context_ttl_seconds
        self._access_lock = threading.Lock()
        self._access_counts: Counter[tuple[str, str]] = Counter()
        self._recent_access: deque[dict] = deque(maxlen=250)

    # -- working context
    def set_context(
        self,
        run_id: str,
        agent_id: str,
        key: str,
        value: dict[str, Any],
        *,
        version: int | None = None,
        ttl_seconds: int | None = None,
        actor: str | None = None,
    ) -> ContextEntry:
        """Store a run-scoped context entry and return the persisted record.

        The TTL is mandatory: working memory is temporary, SQLite is the
        durable source of truth. ``version`` auto-increments on overwrite so a
        consumer can tell a refreshed value from the one it cached.

        Raises:
            ValueError: when an identifier is empty, the TTL is not positive,
                or ``value`` looks like it contains a credential.
        """
        run_id = _require_segment(run_id, "run_id")
        agent_id = _require_segment(agent_id, "agent_id")
        key = _require_segment(key, "key")

        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive; working context must expire")

        secret_path = _find_secret(value)
        if secret_path is not None:
            raise ValueError(
                f"refusing to store secret-looking field {secret_path!r} in shared memory; "
                "keep credentials in .env and out of agent context"
            )

        storage_key = context_key(run_id, agent_id, key)
        previous = self.get_context(run_id, agent_id, key)
        next_version = version if version is not None else (previous.version + 1 if previous else 1)

        entry = ContextEntry(
            run_id=run_id,
            agent_id=agent_id,
            key=key,
            value=value,
            version=next_version,
        )
        self.backend.set(storage_key, entry.model_dump_json(), ttl_seconds=ttl)
        self._record_access(actor, "write", run_id, key, 1)
        return entry

    def get_context(
        self, run_id: str, agent_id: str, key: str, *, actor: str | None = None
    ) -> ContextEntry | None:
        """Return one context entry, or ``None`` when absent or expired."""
        raw = self.backend.get(context_key(run_id, agent_id, key))
        entry = ContextEntry.model_validate_json(raw) if raw is not None else None
        self._record_access(actor, "read", run_id, key, int(entry is not None))
        return entry

    def list_run_context(self, run_id: str, *, actor: str | None = None) -> list[ContextEntry]:
        """Return every live context entry for a run, ordered by agent and key."""
        entries = self._context_entries(context_pattern(run_id))
        self._record_access(actor, "list", run_id, None, len(entries))
        return sorted(entries, key=lambda entry: (entry.agent_id, entry.key))

    def inspect_context(self) -> list[ContextEntry]:
        """Read current entries without recording an agent access."""
        entries = self._context_entries(f"{KEY_PREFIX}:run:*:{CONTEXT_SEGMENT}:*:*")
        return sorted(entries, key=lambda entry: entry.updated_at, reverse=True)

    def _context_entries(self, pattern: str) -> list[ContextEntry]:
        entries: list[ContextEntry] = []
        for storage_key in self.backend.keys(pattern):
            raw = self.backend.get(storage_key)
            if raw is not None:
                entries.append(ContextEntry.model_validate_json(raw))
        return entries

    def _record_access(self, actor, operation, run_id, key, count):
        if actor is None:
            return
        with self._access_lock:
            self._access_counts[actor, operation] += 1
            self._recent_access.appendleft({
                "agent": actor, "operation": operation, "run_id": run_id,
                "key": key, "entries": count, "at": utc_now(),
            })

    def access_snapshot(self) -> dict:
        with self._access_lock:
            return {
                "counts": [
                    {"agent": agent, "operation": operation, "count": count}
                    for (agent, operation), count in sorted(self._access_counts.items())
                ],
                "recent": list(self._recent_access),
            }

    # -- typed stream events
    def publish_event(self, stream: str, event: StreamEvent) -> str:
        """Append a typed event to a stream and return its message id.

        No TTL and no trimming happen here on purpose: an unconsumed event is
        unpersisted work, and trimming is the write-back worker's job once the
        SQLite transaction has committed.
        """
        stream = _require_text(stream, "stream")
        if not isinstance(event, StreamEvent):
            raise TypeError(f"publish_event expects a StreamEvent, got {type(event).__name__}")

        fields = {
            "event_id": event.event_id,
            "event_type": event.event_type.value,
            "run_id": event.run_id,
            "source_agent": event.source_agent,
            "version": str(event.version),
            "created_at": event.created_at,
            "payload": json.dumps(event.payload, separators=(",", ":"), default=str),
            # Store the full model too: consumers get an exact, validated
            # round-trip instead of reassembling fields by hand.
            "event": event.model_dump_json(),
        }
        return self.backend.xadd(stream, fields)

    def ensure_consumer_group(self, stream: str, group: str) -> bool:
        """Create a consumer group if it does not exist yet."""
        return self.backend.ensure_group(
            _require_text(stream, "stream"), _require_text(group, "group")
        )

    def read_events(
        self,
        stream: str,
        group: str,
        consumer: str,
        count: int = 10,
        *,
        replay: bool = False,
    ) -> list[StreamMessage]:
        """Deliver new events or replay pending events owned by this consumer."""
        if count <= 0:
            raise ValueError("count must be positive")
        rows = self.backend.xreadgroup(
            _require_text(stream, "stream"),
            _require_text(group, "group"),
            _require_text(consumer, "consumer"),
            count=count,
            **({"replay": True} if replay else {}),
        )
        messages: list[StreamMessage] = []
        for message_id, fields in rows:
            event = self._decode_event(fields)
            messages.append(StreamMessage(message_id=message_id, event=event))
        return messages

    def pending_events(self, stream: str, group: str) -> list[PendingMessage]:
        """Inspect entries delivered but not yet acknowledged."""
        return self.backend.xpending(
            _require_text(stream, "stream"), _require_text(group, "group")
        )

    def ack_event(self, stream: str, group: str, message_id: str) -> bool:
        """Acknowledge one event; call this only after durable persistence."""
        return self.backend.xack(
            _require_text(stream, "stream"),
            _require_text(group, "group"),
            _require_text(message_id, "message_id"),
        )

    def close(self) -> None:
        """Close the underlying backend."""
        self.backend.close()

    # -- internals
    @staticmethod
    def _decode_event(fields: dict[str, str]) -> StreamEvent:
        encoded = fields.get("event")
        if encoded:
            return StreamEvent.model_validate_json(encoded)
        return StreamEvent(
            event_id=fields["event_id"],
            event_type=StreamEventType(fields["event_type"]),
            run_id=fields["run_id"],
            source_agent=fields["source_agent"],
            payload=json.loads(fields.get("payload") or "{}"),
            version=int(fields.get("version", 1)),
            created_at=fields.get("created_at") or utc_now(),
        )
