"""Fixed dashboard checks for the components in this checkout."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from integrations.jira_client import JiraAdapter
from shared.config import DEFAULT_OPENROUTER_API_KEY
from shared.llm_client import OpenRouterClient
from shared.memory import RedisMemoryBackend

ROOT = Path(__file__).resolve().parent.parent
TRACK_A = (
    "test_shared.py", "test_jira_client.py", "test_shared_memory.py",
    "test_orchestrator_persistence.py", "test_plan_agent.py",
    "test_orchestrator_graph.py", "test_hitl_dashboard.py", "test_plan_review_jira.py",
)
UNAVAILABLE = {
    ("b", "quality"): "Track B has delivery stubs and no isolated Code or CI/CD suite.",
    ("b", "live"): "GitHub and deployment adapters are not wired into this checkout.",
    ("c", "live"): (
        "Monitoring uses simulated telemetry. Live Prometheus and log adapters are missing."
    ),
    ("integrated", "live"): (
        "Full live integration requires Code, CI/CD, merge and monitoring adapters."
    ),
}
CHECKS = {
    "quality": "pytest and Ruff use the repository pyproject.toml.",
    "live": (
        "LLM and Jira: OPENROUTER_* and JIRA_* in .env (see .env.example). "
        "Redis: REDIS_URL in .env. Workflow live mode: live_planning in track-a.ini "
        "or track-a.local.ini. These checks run independently of workflow mode."
    ),
}


class DashboardChecks:
    def __init__(self, settings):
        self.settings = settings
        self.lock = Lock()
        self.job = None

    def snapshot(self):
        with self.lock:
            if self.job is None:
                return None
            job = self.job.copy()
            job["steps"] = [step.copy() for step in job["steps"]]
            job["elapsed"] = round(monotonic() - job.pop("started"), 1) if (
                job["state"] == "running"
            ) else job.pop("elapsed")
            job.pop("started", None)
            return job

    def start(self, scope, mode):
        with self.lock:
            if self.job and self.job["state"] == "running":
                raise ValueError("A test run is already active.")
            self.job = {
                "scope": scope, "mode": mode, "state": "running",
                "started": monotonic(), "steps": [],
            }
            Thread(target=self._run, args=(scope, mode), daemon=True).start()

    def _run(self, scope, mode):
        blocked = UNAVAILABLE.get((scope, mode))
        if blocked:
            self._step("Required components", lambda: ("blocked", blocked))
        if mode == "quality" and not blocked:
            self._quality(scope)
        elif mode == "live" and scope in {"a", "integrated"}:
            self._step("Planning model API", self._llm)
            self._step("Jira project API", self._jira)
            self._step("Redis PING", self._redis)
        with self.lock:
            states = {step["state"] for step in self.job["steps"]}
            self.job.update(
                state=next((state for state in ("failed", "blocked") if state in states), "passed"),
                elapsed=round(monotonic() - self.job["started"], 1),
            )

    def _step(self, name, check: Callable):
        step = {"name": name, "state": "running", "output": ""}
        with self.lock:
            self.job["steps"].append(step)
        try:
            state, output = check()
        except Exception as exc:
            state, output = "failed", f"{type(exc).__name__}: check could not complete."
        for secret in (self.settings.openrouter_api_key, self.settings.jira_api_token):
            if secret:
                output = output.replace(secret, "[redacted]")
        with self.lock:
            step.update(state=state, output=output[-12000:])

    def _quality(self, scope):
        if scope == "a":
            paths = ["shared", "integrations/jira_client.py", "agents/plan_agent",
                     "orchestrator", "hitl_dashboard"]
            tests = [f"tests/{name}" for name in TRACK_A]
        elif scope == "c":
            paths = ["agents/monitoring_agent"]
            tests = ["tests/test_monitoring_agent.py"]
        else:
            paths, tests = ["."], ["tests"]
        self._step("Ruff", lambda: self._command("ruff", ["check", *paths, *(
            tests if scope != "integrated" else []
        )]))
        self._step("pytest", lambda: self._command("pytest", ["-q", *tests]))

    @staticmethod
    def _command(module, arguments):
        result = subprocess.run(
            [sys.executable, "-m", module, *arguments], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, check=False,
        )
        return ("failed" if result.returncode else "passed", result.stdout + result.stderr)

    def _llm(self):
        if self.settings.openrouter_api_key.strip() in {"", DEFAULT_OPENROUTER_API_KEY}:
            return "blocked", "Set OPENROUTER_API_KEY in .env."
        llm = OpenRouterClient(settings=self.settings, timeout=10)
        try:
            llm.complete("Reply with OK.", max_tokens=1024)
            return "passed", f"{llm.plan_model} returned a response to a test prompt."
        finally:
            llm.close()

    def _jira(self):
        if not self.settings.jira_configured:
            return "blocked", "Set JIRA_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env."
        jira = JiraAdapter(settings=self.settings)
        client = jira.client
        try:
            client.project(jira.project_key)
        finally:
            client.close()
        return "passed", "The configured Jira project is readable."

    def _redis(self):
        backend = RedisMemoryBackend(self.settings.redis_url)
        try:
            if not backend.ping():
                return "failed", "Redis did not answer PING."
        finally:
            backend.close()
        return "passed", "Redis returned PONG."
