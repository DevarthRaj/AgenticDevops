"""Recent agent activity for the local dashboard."""

from collections import deque
from datetime import datetime, timezone
from threading import Lock
from time import monotonic
from uuid import uuid4

from .persistence import reject_secrets


class AgentActivity:
    def __init__(self, settings):
        self._entries = deque(maxlen=250)
        self._lock = Lock()
        self._secrets = tuple(filter(None, (
            settings.openrouter_api_key, settings.jira_api_token,
        )))

    def _safe(self, value):
        if isinstance(value, dict):
            return {key: self._safe(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._safe(item) for item in value]
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "[redacted]")
            return value[:8000]
        return value

    def _payload(self, value):
        try:
            reject_secrets(value)
        except ValueError:
            return {"message": "Payload withheld because it looks like credential data."}
        return self._safe(value)

    def start(self, agent, operation, run_id, request):
        entry = {
            "id": uuid4().hex, "agent": agent, "operation": operation, "run_id": run_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "request": self._payload(request), "response": None, "state": "running",
            "reason": "Waiting for the agent to respond.", "_started": monotonic(),
        }
        with self._lock:
            self._entries.appendleft(entry)
        return entry

    def finish(self, entry, response, reason, state="completed"):
        with self._lock:
            entry.update(
                response=self._payload(response), reason=reason, state=state,
                _elapsed=monotonic() - entry["_started"],
            )

    def clear(self):
        with self._lock:
            self._entries.clear()

    def snapshot(self):
        with self._lock:
            now = monotonic()
            return [
                {**{key: value for key, value in entry.items() if not key.startswith("_")},
                 "elapsed": round(entry.get("_elapsed", now - entry["_started"]), 1)}
                for entry in self._entries
            ]
