"""Transfer stream events into SQLite before acknowledging delivery."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from threading import Event, RLock

from shared.memory import SharedMemoryClient
from shared.memory.store import context_key

from .persistence import SQLitePersistence, reject_secrets

logger = logging.getLogger(__name__)
EVENT_STREAM = "agentops:events"


class WriteBackWorker:
    """Use one worker per consumer name and reuse that name after restart."""

    def __init__(
        self,
        memory: SharedMemoryClient,
        persistence: SQLitePersistence,
        *,
        stream: str = EVENT_STREAM,
        group: str = "sqlite-writeback",
        consumer: str = "sqlite-worker",
    ) -> None:
        self.memory = memory
        self.persistence = persistence
        self.stream = stream
        self.group = group
        self.consumer = consumer
        self.lock = RLock()

    def flush_once(self, count: int = 10) -> int:
        with self.lock:
            return self._flush_once(count)

    def _flush_once(self, count: int) -> int:
        self.memory.ensure_consumer_group(self.stream, self.group)
        messages = self.memory.read_events(
            self.stream, self.group, self.consumer, count, replay=True
        ) or self.memory.read_events(self.stream, self.group, self.consumer, count)
        acknowledged = 0
        for message in messages:
            context = self.memory.list_run_context(message.event.run_id)
            self.persistence.commit_event(message.event, context)
            acknowledged += self.memory.ack_event(self.stream, self.group, message.message_id)
        return acknowledged

    def restore_context(self) -> int:
        """Restore unexpired snapshots into a fresh backend before accepting work."""
        restored = 0
        now = datetime.now(timezone.utc)
        for entry in self.persistence.snapshots():
            age = (now - datetime.fromisoformat(entry.updated_at)).total_seconds()
            remaining = math.floor(self.memory.ttl_seconds - max(0, age))
            if remaining <= 0:
                continue
            current = self.memory.get_context(entry.run_id, entry.agent_id, entry.key)
            snapshot_version = (entry.updated_at, entry.version)
            if current and (current.updated_at, current.version) >= snapshot_version:
                continue
            reject_secrets(entry.model_dump(mode="json"))
            key = context_key(entry.run_id, entry.agent_id, entry.key)
            self.memory.backend.set(key, entry.model_dump_json(), ttl_seconds=remaining)
            restored += 1
        return restored

    def run(self, stop: Event, *, interval_seconds: float = 0.5) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.restore_context()
        while not stop.is_set():
            try:
                processed = self.flush_once()
            except Exception:
                logger.exception("Write-back failed; uncommitted messages remain pending")
                processed = 0
            if not processed:
                stop.wait(interval_seconds)
