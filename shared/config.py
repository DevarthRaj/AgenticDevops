"""Runtime configuration for AgentOps.

Every value can be supplied through an environment variable or a local ``.env``
file. ``pydantic-settings`` upper-cases field names automatically, so
``openrouter_api_key`` is read from ``OPENROUTER_API_KEY``.

The module deliberately contains no agent-specific logic: it is the single
switchboard that keeps Track A (orchestration/HITL) independent of the model
provider and of Tracks B and C.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()

# Agent relationship modes.
#
# ``standalone``  -> Track A runs with local stubs; no Jira, no GitHub, no Docker.
# ``integrated``  -> Track A talks to the real Track B/C adapters over the
#                    protocol interfaces declared in ``shared.interfaces``.
AgentOpsMode = Literal["standalone", "integrated"]

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_API_KEY = "dummy-key"
# High-complexity work: planning, code generation.
DEFAULT_PLAN_MODEL = "deepseek/deepseek-chat-v3-0324:free"
# Cheap triage work: routing, log summarisation, gate decisions.
DEFAULT_FAST_MODEL = "meta-llama/llama-3.3-70b-instruct:free"

DEFAULT_JIRA_PROJECT_KEY = "AGOPS"
DEFAULT_SQLITE_DB_PATH = "./agentops_state.db"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
# Working context is temporary by design; 24 hours outlives any single run.
DEFAULT_MEMORY_CONTEXT_TTL_SECONDS = 86400


class Settings(BaseSettings):
    """Typed, validated application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- OpenRouter (all LLM inference is remote; no local GPU needed) ---
    openrouter_api_key: str = DEFAULT_OPENROUTER_API_KEY
    openrouter_base_url: str = DEFAULT_OPENROUTER_BASE_URL
    openrouter_plan_model: str = DEFAULT_PLAN_MODEL
    openrouter_fast_model: str = DEFAULT_FAST_MODEL

    # --- Jira (Plan Agent ticket sync; optional in standalone mode) ---
    jira_url: str = ""
    jira_email: str = ""
    jira_api_token: str = ""
    jira_project_key: str = Field(default=DEFAULT_JIRA_PROJECT_KEY, min_length=1)

    # --- GitHub & Docker (Track B Code and CI/CD agents) ---
    github_token: str = ""
    github_repo: str = ""
    docker_deploy_enabled: bool = False

    # --- Orchestrator persistence ---
    sqlite_db_path: str = DEFAULT_SQLITE_DB_PATH

    # --- Shared memory (Redis working context + typed stream events) ---
    # Redis is optional: standalone mode and offline tests use the in-memory
    # backend, so a missing server never blocks Track A development.
    redis_enabled: bool = False
    redis_url: str = DEFAULT_REDIS_URL
    memory_context_ttl_seconds: int = DEFAULT_MEMORY_CONTEXT_TTL_SECONDS

    # --- Isolation switch ---
    agentops_mode: AgentOpsMode = "standalone"
    agentops_live_planning: bool = False

    @property
    def is_standalone(self) -> bool:
        """True when Track A must not reach out to Track B/C services."""
        return self.agentops_mode == "standalone"

    @property
    def jira_configured(self) -> bool:
        """True when the three Jira credentials are present."""
        return bool(self.jira_url and self.jira_email and self.jira_api_token)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    Cached, so importing modules in a request path never re-reads ``.env``.
    Call ``get_settings.cache_clear()`` in tests that mutate the environment.
    """
    return Settings()


settings: Settings = get_settings()
"""Convenience singleton for call sites that only need to read settings."""
