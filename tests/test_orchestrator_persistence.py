from unittest.mock import patch

import pytest

from orchestrator.persistence import SQLitePersistence
from orchestrator.writeback import EVENT_STREAM, WriteBackWorker
from shared.memory import InMemoryBackend, SharedMemoryClient, StreamEvent, StreamEventType
from shared.schemas import GateDecision, GateType, initial_state


@pytest.fixture
def store(tmp_path):
    return SQLitePersistence(tmp_path / "agentops.db")


@pytest.fixture
def memory():
    return SharedMemoryClient(InMemoryBackend())


@pytest.fixture
def event():
    return StreamEvent(event_type=StreamEventType.PLAN_CREATED, run_id="run", source_agent="plan")


def test_state_survives_reopen(store):
    state = initial_state("run", "Add a health check")
    store.save_run(state)
    assert SQLitePersistence(store.path).get_run("run") == state


def test_writeback_recovers_delivery_before_commit(store, memory, event):
    worker = WriteBackWorker(memory, store)
    mid = memory.publish_event(EVENT_STREAM, event)
    with (
        patch.object(store, "commit_event", side_effect=OSError("disk unavailable")),
        pytest.raises(OSError, match="disk unavailable"),
    ):
        worker.flush_once()
    assert memory.pending_events(EVENT_STREAM, worker.group)[0].message_id == mid
    assert store.get_event(event.event_id) is None
    assert WriteBackWorker(memory, store).flush_once() == 1
    assert store.get_event(event.event_id) == event


def test_committed_delivery_replays_when_ack_fails(store, memory, event):
    worker = WriteBackWorker(memory, store)
    memory.publish_event(EVENT_STREAM, event)
    acknowledge = memory.ack_event

    def fail_ack(*args):
        assert store.get_event(event.event_id) == event
        raise OSError("connection interrupted")

    with (
        patch.object(memory, "ack_event", side_effect=fail_ack),
        pytest.raises(OSError, match="connection interrupted"),
    ):
        worker.flush_once()
    with patch.object(memory, "ack_event", wraps=acknowledge) as ack:
        assert worker.flush_once() == 1
        ack.assert_called_once()
    assert store.commit_event(event) is False
    assert memory.pending_events(EVENT_STREAM, worker.group) == []


def test_restore_preserves_context_metadata(store, memory, event):
    entry = memory.set_context("run", "plan", "status", {"phase": "approved"}, version=3)
    memory.publish_event(EVENT_STREAM, event)
    assert WriteBackWorker(memory, store).flush_once() == 1
    fresh = SharedMemoryClient(InMemoryBackend())
    worker = WriteBackWorker(fresh, SQLitePersistence(store.path))
    assert worker.restore_context() == 1
    assert fresh.get_context("run", "plan", "status") == entry
    assert worker.restore_context() == 0


def test_secret_event_stays_pending(store, memory, event):
    event.payload["api_key"] = "fake-credential"
    memory.publish_event(EVENT_STREAM, event)
    worker = WriteBackWorker(memory, store)
    with pytest.raises(ValueError, match="secret-looking"):
        worker.flush_once()
    assert store.get_event(event.event_id) is None
    assert len(memory.pending_events(EVENT_STREAM, worker.group)) == 1


@pytest.mark.parametrize(
    ("gate", "require"),
    [
        (GateType.GATE_2_MERGE, "require_merge_approval"),
        (GateType.GATE_3_DEPLOY, "require_deploy_approval"),
    ],
)
def test_durable_approval_is_bound_to_artifact_and_latest_decision(store, gate, require):
    decision = GateDecision(thread_id="run", gate=gate, approved=True)
    store.record_decision(decision, "artifact-1")
    verify = getattr(SQLitePersistence(store.path), require)
    verify("run", "artifact-1")
    with pytest.raises(PermissionError):
        verify("run", "artifact-2")

    store.record_decision(decision.model_copy(update={"approved": False}), "artifact-1")
    with pytest.raises(PermissionError):
        verify("run", "artifact-1")
