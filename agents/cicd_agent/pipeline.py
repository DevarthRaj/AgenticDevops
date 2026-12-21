"""CI/CD validation and deployment agent for Track B.

Validates pull requests created by :class:`~agents.code_agent.CodeAgent` by
checking/polling GitHub Actions CI status, merges approved pull requests, and
deploys the resulting build (deterministically offline in ``dry_run`` mode, or
via Docker CLI when live Docker deployment is explicitly enabled).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from integrations.github_client import DEFAULT_DRY_RUN_REPO, GitHubAdapter
from shared.config import Settings, get_settings
from shared.schemas import AgentOpsState, DeploymentArtifact, PullRequestArtifact

__all__ = ["CicdAgent", "cicd_node", "deploy_node", "merge_node"]

DEFAULT_APP_PORT = 8000
_DOCKER_TAG_RE = re.compile(r"[^a-z0-9._-]+")
_DOCKER_REPO_RE = re.compile(r"[^a-z0-9._/-]+")
_TERMINAL_CI_STATUSES = frozenset({"passed", "failed"})


def _is_dry_run(state: dict[str, Any], settings: Settings) -> bool:
    """Return True when state forces dry-run mode or GITHUB_TOKEN is unset."""
    if state.get("dry_run"):
        return True
    token = str(getattr(settings, "github_token", "") or "").strip()
    if not token:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
    return not token


def _extract_pr_artifact(state: dict[str, Any]) -> PullRequestArtifact:
    """Extract and validate the pull request artifact from graph state.

    Accepts either ``pr_artifact`` (used by Track B's ``code_node``) or
    ``pull_request`` (the key declared in ``shared.schemas.AgentOpsState``).
    """
    raw = state.get("pr_artifact")
    if raw is None:
        raw = state.get("pull_request")
    if raw is None:
        raise ValueError("state must include 'pr_artifact' or 'pull_request'")
    if isinstance(raw, PullRequestArtifact):
        return raw
    return PullRequestArtifact.model_validate(raw)


def _docker_slug(value: str, pattern: re.Pattern[str], fallback: str, max_length: int) -> str:
    cleaned = pattern.sub("-", value.lower()).strip("-._/")
    if not cleaned:
        return fallback
    return cleaned[:max_length].rstrip("-._/") or fallback


def _docker_deploy_enabled(state: dict[str, Any], settings: Settings) -> bool:
    if "docker_deploy" in state:
        return bool(state["docker_deploy"])
    if getattr(settings, "docker_deploy_enabled", False):
        return True
    env_flag = os.environ.get("DOCKER_DEPLOY_ENABLED", "").strip().lower()
    return env_flag in {"1", "true", "yes"}


class CicdAgent:
    """Validates PR CI status, merges approved PRs, and handles deployment.

    Args:
        github: Optional pre-built :class:`GitHubAdapter`. Defaults to creating
            one configured with ``settings`` and ``dry_run``.
        settings: Injected settings; falls back to cached global settings.
        dry_run: When true, performs a single CI check without sleeping and
            returns deterministic deployment metadata without running Docker.
        poll_interval_seconds: Delay between CI status polls in live mode.
        max_polls: Maximum CI status polling attempts in live mode.
    """

    def __init__(
        self,
        github: GitHubAdapter | None = None,
        settings: Settings | None = None,
        dry_run: bool = False,
        poll_interval_seconds: float = 5.0,
        max_polls: int = 12,
    ) -> None:
        self.settings = settings or get_settings()
        self.dry_run = dry_run
        self.poll_interval_seconds = max(0.0, float(poll_interval_seconds))
        self.max_polls = max(1, int(max_polls))
        self.github = (
            github
            if github is not None
            else GitHubAdapter(settings=self.settings, dry_run=self.dry_run)
        )

    # -------------------------------------------------------------- operations
    def validate(self, state: dict[str, Any]) -> PullRequestArtifact:
        """Check (or poll in live mode) CI status for the PR in ``state``."""
        pr = _extract_pr_artifact(state)
        repo_url = str(state.get("repo_url", "") or "").strip()

        if self.dry_run:
            raw_status = self.github.get_ci_status(pr.branch_name, repo_url)
            status = str(raw_status).strip().lower() or "pending"
            return pr.model_copy(update={"ci_status": status})

        status = "pending"
        for attempt in range(1, self.max_polls + 1):
            raw_status = self.github.get_ci_status(pr.branch_name, repo_url)
            status = str(raw_status).strip().lower() or "pending"
            if status in _TERMINAL_CI_STATUSES:
                return pr.model_copy(update={"ci_status": status})
            if attempt < self.max_polls:
                time.sleep(self.poll_interval_seconds)

        return pr.model_copy(update={"ci_status": "pending"})

    def merge(self, state: dict[str, Any]) -> PullRequestArtifact:
        """Merge the approved PR and return the updated PR artifact."""
        pr = _extract_pr_artifact(state)
        repo_url = str(state.get("repo_url", "") or "").strip()

        merged = self.github.merge_pull_request(pr.branch_name, repo_url)
        if not merged:
            raise RuntimeError(
                f"Failed to merge pull request for branch {pr.branch_name!r}"
            )
        return pr.model_copy()

    def deploy_release(self, state: dict[str, Any]) -> DeploymentArtifact:
        """Deploy the already-merged build (no PR merge call)."""
        pr = _extract_pr_artifact(state)
        repo_url = str(state.get("repo_url", "") or "").strip()

        repo_name = self._resolve_image_repo(repo_url)
        tag_slug = _docker_slug(pr.branch_name, _DOCKER_TAG_RE, "latest", 128)
        image_tag = f"{repo_name}:{tag_slug}"
        port = int(getattr(self.settings, "app_port", DEFAULT_APP_PORT) or DEFAULT_APP_PORT)
        endpoint_url = f"http://localhost:{port}"

        if self.dry_run:
            return DeploymentArtifact(
                image_tag=image_tag,
                container_status="simulated",
                endpoint_url=endpoint_url,
            )

        if not _docker_deploy_enabled(state, self.settings):
            return DeploymentArtifact(
                image_tag=image_tag,
                container_status="skipped",
                endpoint_url="",
            )

        container_name = _docker_slug(
            f"agentops-{repo_name.replace('/', '-')}-{tag_slug}",
            _DOCKER_TAG_RE,
            "agentops-app",
            63,
        )
        build_context = str(state.get("repo_path") or state.get("build_context") or ".").strip()
        self._deploy_with_docker(image_tag, container_name, build_context, port)
        return DeploymentArtifact(
            image_tag=image_tag,
            container_status="running",
            endpoint_url=endpoint_url,
        )

    def deploy(self, state: dict[str, Any]) -> DeploymentArtifact:
        """Merge the approved PR and deploy the build (backward-compatible)."""
        self.merge(state)
        return self.deploy_release(state)

    # ----------------------------------------------------- CicdAgentProtocol
    def run_validation(self, state: AgentOpsState) -> PullRequestArtifact:
        """Satisfy :class:`~shared.interfaces.CicdAgentProtocol`."""
        return self.validate(dict(state))

    def run_deployment(self, state: AgentOpsState) -> DeploymentArtifact:
        """Satisfy :class:`~shared.interfaces.CicdAgentProtocol`."""
        return self.deploy(dict(state))

    # --------------------------------------------------------------- internals
    def _resolve_image_repo(self, repo_url: str) -> str:
        candidate = repo_url or str(getattr(self.settings, "github_repo", "") or "").strip()
        if candidate:
            try:
                parsed = self.github._parse_repo_name(candidate)
            except ValueError:
                parsed = candidate
        else:
            parsed = DEFAULT_DRY_RUN_REPO
        return _docker_slug(parsed, _DOCKER_REPO_RE, "agentops/sample-app", 120)

    @staticmethod
    def _deploy_with_docker(
        image_tag: str,
        container_name: str,
        build_context: str,
        port: int,
    ) -> None:
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise RuntimeError("Docker CLI is not installed or not available on PATH.")

        context_path = Path(build_context)
        dockerfile = context_path / "Dockerfile"
        if not dockerfile.is_file():
            raise RuntimeError(f"Dockerfile not found in build context {build_context!r}.")

        try:
            subprocess.run(
                [docker_bin, "build", "-t", image_tag, str(context_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=300,
            )
            subprocess.run(
                [
                    docker_bin,
                    "run",
                    "-d",
                    "--name",
                    container_name,
                    "-p",
                    f"{port}:{port}",
                    image_tag,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise RuntimeError(f"Docker deployment failed: {detail}") from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f"Docker deployment failed: {exc}") from exc


# ------------------------------------------------------------- LangGraph nodes
def cicd_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph-compatible node that validates the PR's CI status.

    Defaults to ``dry_run=True`` when ``state.get("dry_run")`` is truthy or
    ``GITHUB_TOKEN`` is unset. Increments ``retry_count`` when CI fails.
    """
    settings = get_settings()
    dry_run = _is_dry_run(state, settings)
    agent = CicdAgent(settings=settings, dry_run=dry_run)
    artifact = agent.validate(state)

    update: dict[str, Any] = {"pr_artifact": artifact.model_dump()}
    if artifact.ci_status == "failed":
        update["retry_count"] = int(state.get("retry_count", 0) or 0) + 1
    return update


def merge_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph-compatible node that merges an approved PR without deploying."""
    settings = get_settings()
    dry_run = _is_dry_run(state, settings)
    agent = CicdAgent(settings=settings, dry_run=dry_run)
    artifact = agent.merge(state)
    return {"pr_artifact": artifact.model_dump()}


def deploy_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph-compatible node that deploys an already-merged build.

    Updates ``"deployment"`` to match ``AgentOpsState`` in ``shared/schemas.py``.
    """
    settings = get_settings()
    dry_run = _is_dry_run(state, settings)
    agent = CicdAgent(settings=settings, dry_run=dry_run)
    artifact = agent.deploy_release(state)
    return {"deployment": artifact.model_dump()}
