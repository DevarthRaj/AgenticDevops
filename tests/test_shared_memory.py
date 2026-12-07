"""Offline tests for the shared-memory contracts and in-memory backend.

No Redis server, no Docker and no sleeping: TTL behaviour is exercised through
an injected monotonic clock, which keeps the suite fast and deterministic.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from shared.config import Settings
from shared.memory import (
    InMemoryBackend,
    MemoryBackend,
    SharedMemoryClient,
    StreamEvent,
    StreamEventType,
    build_backend,
    context_key,
)

EVENTS_STREAM = "agentops:events"
WRITEBACK_GROUP = "writeback"


@pytest.fixture
def clock() -> list[float]:
    """Mutable monotonic clock so TTL tests never sleep."""
    return [1_000.0]


@pytest.fixture
def backend(clock: list[float]) -> InMemoryBackend:
    return InMemoryBackend(time_source=lambda: clock[0])


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, memory_context_ttl_seconds=60)


@pytest.fixture
def client(backend: InMemoryBackend, settings: Settings) -> SharedMemoryClient:
    return SharedMemoryClient(backend=backend, settings=settings)


def make_event(
    event_type: StreamEventType = StreamEventType.PLAN_CREATED,
    *,
    run_id: str = "run-1",
    payload: dict | None = None,
) -> StreamEvent:
    return StreamEvent(
        event_type=event_type,
        run_id=run_id,
        source_agent="plan_agent",
        payload=payload or {"epic": "AGOPS-1"},
    )


# ------------------------------------------------------------------ namespacing
def test_context_key_is_namespaced_per_run_and_agent() -> None:
    assert context_key("run-7", "plan_agent", "plan") == (
        "agentops:run:run-7:context:plan_agent:plan"
    )


def test_set_context_writes_only_the_namespaced_key(
    client: SharedMemoryClient, backend: InMemoryBackend
) -> None:
    client.set_context("run-7", "plan_agent", "plan", {"epic": "AGOPS-1"})

    assert backend.keys("agentops:*") == [context_key("run-7", "plan_agent", "plan")]


def test_context_is_isolated_per_run(client: SharedMemoryClient) -> None:
    client.set_context("run-1", "plan_agent", "plan", {"epic": "AGOPS-1"})
    client.set_context("run-2", "plan_agent", "plan", {"epic": "AGOPS-2"})

    assert [entry.value["epic"] for entry in client.list_run_context("run-1")] == ["AGOPS-1"]
    assert [entry.value["epic"] for entry in client.list_run_context("run-2")] == ["AGOPS-2"]


def test_list_run_context_orders_by_agent_then_key(client: SharedMemoryClient) -> None:
    client.set_context("run-1", "cicd_agent", "build", {"status": "passed"})
    client.set_context("run-1", "code_agent", "pr", {"number": 4})
    client.set_context("run-1", "code_agent", "branch", {"name": "feature/x"})

    entries = client.list_run_context("run-1")

    assert [(entry.agent_id, entry.key) for entry in entries] == [
        ("cicd_agent", "build"),
        ("code_agent", "branch"),
        ("code_agent", "pr"),
    ]


# --------------------------------------------------------------------- metadata
def test_context_starts_at_version_one(client: SharedMemoryClient) -> None:
    entry = client.set_context("run-1", "plan_agent", "plan", {"epic": "AGOPS-1"})

    assert entry.version == 1
    assert client.get_context("run-1", "plan_agent", "plan") == entry


def test_context_version_increments_on_overwrite(client: SharedMemoryClient) -> None:
    client.set_context("run-1", "plan_agent", "plan", {"epic": "AGOPS-1"})
    refreshed = client.set_context("run-1", "plan_agent", "plan", {"epic": "AGOPS-2"})

    assert refreshed.version == 2
    assert refreshed.value == {"epic": "AGOPS-2"}


def test_context_timestamp_is_utc(client: SharedMemoryClient) -> None:
    entry = client.set_context("run-1", "plan_agent", "plan", {})

    parsed = datetime.fromisoformat(entry.updated_at)

    assert parsed.tzinfo is not None
    assert parsed.utcoffset().total_seconds() == 0


def test_missing_context_reads_as_none(client: SharedMemoryClient) -> None:
    assert client.get_context("run-1", "plan_agent", "missing") is None


# -------------------------------------------------------------------------- ttl
def test_context_expires_at_the_configured_ttl(
    client: SharedMemoryClient, clock: list[float]
) -> None:
    client.set_context("run-1", "plan_agent", "plan", {"epic": "AGOPS-1"})

    clock[0] += 59
    assert client.get_context("run-1", "plan_agent", "plan") is not None

    clock[0] += 2
    assert client.get_context("run-1", "plan_agent", "plan") is None
    assert client.list_run_context("run-1") == []


def test_explicit_ttl_overrides_the_default(client: SharedMemoryClient, clock: list[float]) -> None:
    client.set_context("run-1", "plan_agent", "plan", {}, ttl_seconds=5)

    clock[0] += 6

    assert client.get_context("run-1", "plan_agent", "plan") is None


def test_non_positive_ttl_is_rejected(client: SharedMemoryClient) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        client.set_context("run-1", "plan_agent", "plan", {}, ttl_seconds=0)


# ------------------------------------------------------------------ secret guard
def test_secret_field_name_is_rejected(client: SharedMemoryClient) -> None:
    with pytest.raises(ValueError, match="secret-looking"):
        client.set_context("run-1", "plan_agent", "creds", {"api_key": "sk-live-123"})


def test_nested_secret_field_is_rejected(client: SharedMemoryClient) -> None:
    with pytest.raises(ValueError, match=r"config\.password"):
        client.set_context(
            "run-1", "plan_agent", "config", {"config": {"password": "hunter2"}}
        )


def test_secret_assignment_in_free_text_is_rejected(client: SharedMemoryClient) -> None:
    with pytest.raises(ValueError, match="secret-looking"):
        client.set_context("run-1", "monitoring_agent", "evidence", {"note": "token=abc123"})


def test_rejected_secret_is_never_written(
    client: SharedMemoryClient, backend: InMemoryBackend
) -> None:
    with pytest.raises(ValueError):
        client.set_context("run-1", "plan_agent", "creds", {"github_token": "ghp_x"})

    assert backend.keys("agentops:*") == []


def test_ordinary_token_metrics_are_allowed(client: SharedMemoryClient) -> None:
    entry = client.set_context(
        "run-1",
        "plan_agent",
        "usage",
        {"max_tokens": 512, "usage": {"prompt_tokens": 12}},
    )

    assert entry.value["max_tokens"] == 512


def test_free_text_mention_of_a_token_is_allowed(client: SharedMemoryClient) -> None:
    entry = client.set_context(
        "run-1", "monitoring_agent", "evidence", {"note": "the token expired during rollout"}
    )

    assert entry.value["note"] == "the token expired during rollout"


# ----------------------------------------------------------------------- streams
def test_publish_then_read_round_trips_the_typed_event(client: SharedMemoryClient) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    event = make_event(
        StreamEventType.PLAN_APPROVED, payload={"epic": "AGOPS-1", "reviewer": "devarth"}
    )

    message_id = client.publish_event(EVENTS_STREAM, event)
    messages = client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")

    assert message_id
    assert len(messages) == 1
    assert messages[0].message_id == message_id
    assert messages[0].event == event


def test_stream_preserves_publish_order(client: SharedMemoryClient) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    client.publish_event(EVENTS_STREAM, make_event(StreamEventType.PLAN_CREATED))
    client.publish_event(EVENTS_STREAM, make_event(StreamEventType.CODE_PR_READY))

    messages = client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")

    assert [message.event.event_type for message in messages] == [
        StreamEventType.PLAN_CREATED,
        StreamEventType.CODE_PR_READY,
    ]


def test_new_messages_are_delivered_only_once(client: SharedMemoryClient) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    client.publish_event(EVENTS_STREAM, make_event())

    assert len(client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")) == 1
    assert client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1") == []

    client.publish_event(EVENTS_STREAM, make_event(StreamEventType.INCIDENT_DETECTED))

    assert len(client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")) == 1


def test_stream_entries_never_expire(client: SharedMemoryClient, clock: list[float]) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    client.publish_event(EVENTS_STREAM, make_event())

    clock[0] += 10 * 365 * 24 * 60 * 60

    assert len(client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")) == 1


def test_publish_rejects_a_plain_dictionary(client: SharedMemoryClient) -> None:
    with pytest.raises(TypeError, match="StreamEvent"):
        client.publish_event(EVENTS_STREAM, {"event_type": "plan.created"})  # type: ignore[arg-type]


# ------------------------------------------------------------ pending / recovery
def test_ack_clears_pending(client: SharedMemoryClient) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    message_id = client.publish_event(EVENTS_STREAM, make_event())
    client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")

    assert [pending.message_id for pending in client.pending_events(
        EVENTS_STREAM, WRITEBACK_GROUP
    )] == [message_id]

    assert client.ack_event(EVENTS_STREAM, WRITEBACK_GROUP, message_id) is True
    assert client.pending_events(EVENTS_STREAM, WRITEBACK_GROUP) == []


def test_ack_of_unknown_message_returns_false(client: SharedMemoryClient) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)

    assert client.ack_event(EVENTS_STREAM, WRITEBACK_GROUP, "0-0") is False


def test_unacked_event_stays_pending_for_recovery(
    client: SharedMemoryClient, clock: list[float]
) -> None:
    client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP)
    client.publish_event(EVENTS_STREAM, make_event())
    client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-1")

    clock[0] += 2.5
    pending = client.pending_events(EVENTS_STREAM, WRITEBACK_GROUP)

    assert len(pending) == 1
    assert pending[0].consumer == "worker-1"
    assert pending[0].idle_ms >= 2_500

    # A second consumer must not see the pending entry again until it is
    # explicitly claimed (claim/reclaim is the write-back worker's job).
    assert client.read_events(EVENTS_STREAM, WRITEBACK_GROUP, "worker-2") == []


def test_consumer_group_creation_is_idempotent(client: SharedMemoryClient) -> None:
    assert client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP) is True
    assert client.ensure_consumer_group(EVENTS_STREAM, WRITEBACK_GROUP) is False


def test_reading_an_unknown_group_raises(client: SharedMemoryClient) -> None:
    with pytest.raises(LookupError, match="does not exist"):
        client.read_events(EVENTS_STREAM, "missing", "worker-1")


# ----------------------------------------------------------------------- wiring
def test_in_memory_backend_satisfies_the_protocol() -> None:
    assert isinstance(InMemoryBackend(), MemoryBackend)


def test_standalone_settings_pick_the_in_memory_backend() -> None:
    backend = build_backend(Settings(_env_file=None))

    assert isinstance(backend, InMemoryBackend)


def test_unreachable_redis_falls_back_to_memory() -> None:
    settings = Settings(
        _env_file=None,
        agentops_mode="integrated",
        redis_url="redis://127.0.0.1:1/0",
    )

    backend = build_backend(settings)

    assert isinstance(backend, InMemoryBackend)


def test_identifiers_are_validated(client: SharedMemoryClient) -> None:
    with pytest.raises(ValueError, match="run_id"):
        client.set_context("  ", "plan_agent", "plan", {})

    with pytest.raises(ValueError, match="must not contain"):
        client.set_context("run:1", "plan_agent", "plan", {})

    with pytest.raises(ValueError, match="stream"):
        client.publish_event("  ", make_event())
