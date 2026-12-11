"""Durable workflow state, approvals, events and context snapshots."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import get_type_hints

from pydantic import TypeAdapter
from typing_extensions import TypedDict

from shared.memory.schemas import ContextEntry, StreamEvent
from shared.memory.store import _find_secret
from shared.schemas import AgentOpsState, GateDecision, GateType

# Pydantic requires typing_extensions.TypedDict on Python 3.10 and 3.11.
_PersistedState = TypedDict("_PersistedState", get_type_hints(AgentOpsState), total=False)
_STATE = TypeAdapter(_PersistedState)


def validate_state(state: dict) -> AgentOpsState:
    return _STATE.validate_python(state)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS committed_events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    event TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_approvals (
    sequence INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    gate TEXT NOT NULL,
    artifact TEXT NOT NULL,
    decision TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gate_lookup ON gate_approvals (run_id, gate, sequence);
CREATE TABLE IF NOT EXISTS context_snapshots (
    run_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    context_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    entry TEXT NOT NULL,
    PRIMARY KEY (run_id, agent_id, context_key)
);
"""


def reject_secrets(value: object) -> None:
    """Apply the working-memory credential guard before durable writes."""
    if _find_secret(value) is not None:
        raise ValueError("refusing to persist secret-looking data")


class SQLitePersistence:
    def __init__(self, path: str | Path) -> None:
        self.path = path
        with self.transaction() as connection:
            connection.executescript(_SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def clear_workflows(self) -> None:
        """Clear AgentOps records and LangGraph checkpoints in one transaction."""
        with self.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
            for table in (
                "checkpoints", "writes", "workflow_runs", "gate_approvals",
                "committed_events", "context_snapshots",
            ):
                if table in tables:
                    connection.execute(f'DELETE FROM "{table}"')

    def save_run(self, state: AgentOpsState) -> None:
        reject_secrets(state)
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO workflow_runs VALUES (?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET state=excluded.state",
                (state["thread_id"], _STATE.dump_json(state).decode()),
            )

    def get_run(self, run_id: str) -> AgentOpsState | None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM workflow_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        return _STATE.validate_json(row[0]) if row else None

    def list_runs(self) -> list[AgentOpsState]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT state FROM workflow_runs ORDER BY rowid").fetchall()
        return [_STATE.validate_json(row[0]) for row in rows]

    def commit_event(self, event: StreamEvent, context: Iterable[ContextEntry] = ()) -> bool:
        """Atomically persist an event and its context. Return false for duplicates."""
        reject_secrets(event.model_dump(mode="json"))
        with self.transaction() as connection:
            changed = connection.execute(
                "INSERT INTO committed_events VALUES (?, ?, ?) ON CONFLICT(event_id) DO NOTHING",
                (event.event_id, event.run_id, event.model_dump_json()),
            ).rowcount
            if not changed:
                return False
            for entry in context:
                if entry.run_id != event.run_id:
                    raise ValueError("context belongs to a different run")
                reject_secrets(entry.model_dump(mode="json"))
                connection.execute(
                    """
                    INSERT INTO context_snapshots VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, agent_id, context_key) DO UPDATE SET
                        version=excluded.version, updated_at=excluded.updated_at,
                        entry=excluded.entry
                    WHERE excluded.updated_at > context_snapshots.updated_at
                       OR (excluded.updated_at = context_snapshots.updated_at
                           AND excluded.version > context_snapshots.version)
                    """,
                    (
                        entry.run_id, entry.agent_id, entry.key, entry.version,
                        entry.updated_at, entry.model_dump_json(),
                    ),
                )
        return True

    def get_event(self, event_id: str) -> StreamEvent | None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT event FROM committed_events WHERE event_id=?", (event_id,)
            ).fetchone()
        return StreamEvent.model_validate_json(row[0]) if row else None

    def snapshots(self) -> list[ContextEntry]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT entry FROM context_snapshots").fetchall()
        return [ContextEntry.model_validate_json(row[0]) for row in rows]

    def record_decision(self, decision: GateDecision, artifact: str) -> None:
        reject_secrets(decision.model_dump(mode="json"))
        reject_secrets(artifact)
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO gate_approvals(run_id, gate, artifact, decision) VALUES (?, ?, ?, ?)",
                (decision.thread_id, decision.gate.value, artifact, decision.model_dump_json()),
            )

    def is_approved(self, run_id: str, gate: GateType, artifact: str) -> bool:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT artifact, decision FROM gate_approvals WHERE run_id=? AND gate=? "
                "ORDER BY sequence DESC LIMIT 1",
                (run_id, gate.value),
            ).fetchone()
        if row is None or row[0] != artifact:
            return False
        return GateDecision.model_validate_json(row[1]).approved

    def require_merge_approval(self, run_id: str, artifact: str) -> None:
        if not self.is_approved(run_id, GateType.GATE_2_MERGE, artifact):
            raise PermissionError("the current change requires merge approval")

    def require_deploy_approval(self, run_id: str, artifact: str) -> None:
        if not self.is_approved(run_id, GateType.GATE_3_DEPLOY, artifact):
            raise PermissionError("the current artifact requires deployment approval")
