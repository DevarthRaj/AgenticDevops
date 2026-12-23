"""CI/CD validation and deployment agent for Track B.

Validates pull requests created by :class:`~agents.code_agent.CodeAgent` by
checking/polling GitHub Actions CI status, merges approved pull requests, and
deploys the resulting build (deterministically offline in ``dry_run`` mode, or
via Docker CLI when live Docker deployment is explicitly enabled).
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from integrations.github_client import DEFAULT_DRY_RUN_REPO, GitHubAdapter
from shared.config import Settings, get_settings
from shared.schemas import AgentOpsState, DeploymentArtifact, PullRequestArtifact

__all__ = ["CicdAgent", "cicd_node", "deploy_node", "merge_node"]

DEFAULT_APP_PORT = 8000
DEFAULT_DOCKER_PORT = 8080
_DOCKER_TAG_RE = re.compile(r"[^a-z0-9._-]+")
_DOCKER_REPO_RE = re.compile(r"[^a-z0-9._/-]+")
_EXPOSE_RE = re.compile(r"^\s*EXPOSE\s+(\d+)", re.IGNORECASE | re.MULTILINE)
_PY_SERVER_RE = re.compile(
    r"\b(fastapi|flask|django|uvicorn|gunicorn|streamlit|starlette|aiohttp|tornado|bottle)\b",
    re.IGNORECASE,
)
_GO_SERVER_RE = re.compile(
    r"\b(net/http|ListenAndServe|gin-gonic|labstack/echo|gofiber|go-chi)\b",
    re.IGNORECASE,
)
_JAVA_SERVER_RE = re.compile(
    r"\b(spring-boot-starter-web|quarkus|micronaut|jetty|tomcat|javalin|vertx)\b",
    re.IGNORECASE,
)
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


def _parse_exposed_port(dockerfile_text: str) -> int | None:
    """Return the first valid port from an ``EXPOSE`` line, or ``None``."""
    match = _EXPOSE_RE.search(dockerfile_text)
    if not match:
        return None
    port = int(match.group(1))
    return port if 1 <= port <= 65535 else None


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _python_server_cmd(context_path: Path) -> str:
    if (context_path / "app" / "main.py").is_file():
        return '["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]'
    if (context_path / "main.py").is_file():
        main_src = _read_text_safe(context_path / "main.py")
        if "fastapi" in main_src.lower() or "starlette" in main_src.lower():
            return '["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]'
        return '["python", "main.py"]'
    if (context_path / "manage.py").is_file():
        return '["python", "manage.py", "runserver", "0.0.0.0:8000"]'
    if (context_path / "app.py").is_file():
        return '["python", "app.py"]'
    return '["python", "-m", "http.server", "8000"]'


_C_SERVER_RE = re.compile(
    r"\b(libmicrohttpd|mongoose|listen\s*\(|SOCK_STREAM|http_server)\b",
    re.IGNORECASE,
)
_SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist"}
)


def _find_files(context_path: Path, pattern: str) -> list[Path]:
    """Recursively find files matching ``pattern``, skipping build/vendor dirs."""
    matches = [
        path
        for path in context_path.rglob(pattern)
        if path.is_file() and not (_SKIP_DIRS & set(path.relative_to(context_path).parts[:-1]))
    ]
    return sorted(matches, key=lambda p: (len(p.relative_to(context_path).parts), str(p)))


def _detect_and_generate_dockerfile(context_path: Path) -> tuple[str, bool]:
    """Safety-net Dockerfile generator when the LLM omits ``Dockerfile``.

    Recursively inspects marker files (``package.json``, ``requirements.txt`` /
    ``pyproject.toml``, ``pom.xml``, ``go.mod``, ``Makefile`` / ``*.c``, and
    ``*.html``) and returns ``(dockerfile_text, is_server)``.
    """
    pkg_matches = _find_files(context_path, "package.json")
    if pkg_matches:
        pkg_json = pkg_matches[0]
        rel_dir = pkg_json.parent.relative_to(context_path).as_posix()
        sub_prefix = "" if rel_dir == "." else f"{rel_dir}/"
        raw_pkg = _read_text_safe(pkg_json)
        try:
            pkg = json.loads(raw_pkg) if raw_pkg else {}
        except ValueError:
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        deps = {
            **(pkg.get("dependencies") if isinstance(pkg.get("dependencies"), dict) else {}),
            **(
                pkg.get("devDependencies")
                if isinstance(pkg.get("devDependencies"), dict)
                else {}
            ),
        }
        has_start = bool(scripts.get("start"))
        has_spa_build = bool(scripts.get("build")) and any(
            name in deps for name in ("react", "vite", "vue", "@angular/core")
        )
        copy_src = "." if rel_dir == "." else rel_dir
        if has_spa_build and not has_start:
            return (
                "FROM node:20-alpine AS build\n"
                "WORKDIR /app\n"
                f"COPY {sub_prefix}package*.json ./\n"
                "RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi\n"
                f"COPY {copy_src} .\n"
                "RUN npm run build\n"
                "FROM nginx:alpine\n"
                "COPY --from=build /app/dist /usr/share/nginx/html\n"
                "EXPOSE 80\n",
                True,
            )
        if has_start:
            return (
                "FROM node:20-alpine\n"
                "WORKDIR /app\n"
                f"COPY {sub_prefix}package*.json ./\n"
                "RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi\n"
                f"COPY {copy_src} .\n"
                "EXPOSE 3000\n"
                'CMD ["npm", "start"]\n',
                True,
            )
        return (
            "FROM node:20-alpine\n"
            "WORKDIR /app\n"
            f"COPY {sub_prefix}package*.json ./\n"
            "RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi\n"
            f"COPY {copy_src} .\n"
            'CMD ["node", "--version"]\n',
            False,
        )

    req_matches = _find_files(context_path, "requirements.txt")
    pyproject_matches = _find_files(context_path, "pyproject.toml")
    if req_matches or pyproject_matches:
        manifest = req_matches[0] if req_matches else pyproject_matches[0]
        app_dir = manifest.parent
        rel_dir = app_dir.relative_to(context_path).as_posix()
        rel_manifest = manifest.relative_to(context_path).as_posix()
        copy_src = "." if rel_dir == "." else rel_dir
        evidence = _read_text_safe(manifest)
        for py_file in _find_files(app_dir, "*.py")[:10]:
            evidence += "\n" + _read_text_safe(py_file)
        install_step = (
            f"COPY {rel_manifest} .\nRUN pip install --no-cache-dir -r {manifest.name}\n"
            if manifest.name == "requirements.txt"
            else f"COPY {rel_manifest} .\nRUN pip install --no-cache-dir .\n"
        )
        if _PY_SERVER_RE.search(evidence):
            cmd = _python_server_cmd(app_dir)
            return (
                "FROM python:3.12-slim\n"
                "WORKDIR /app\n"
                f"{install_step}"
                f"COPY {copy_src} .\n"
                "EXPOSE 8000\n"
                f"CMD {cmd}\n",
                True,
            )
        return (
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            f"{install_step}"
            f"COPY {copy_src} .\n"
            'CMD ["python", "--version"]\n',
            False,
        )

    pom_matches = _find_files(context_path, "pom.xml")
    if pom_matches:
        pom_xml = pom_matches[0]
        rel_dir = pom_xml.parent.relative_to(context_path).as_posix()
        copy_src = "." if rel_dir == "." else rel_dir
        is_server = bool(_JAVA_SERVER_RE.search(_read_text_safe(pom_xml)))
        expose_line = "EXPOSE 8080\n" if is_server else ""
        return (
            "FROM maven:3.9-eclipse-temurin-21 AS build\n"
            "WORKDIR /app\n"
            f"COPY {copy_src} .\n"
            "RUN mvn -B -DskipTests package\n"
            "FROM eclipse-temurin:21-jre-alpine\n"
            "WORKDIR /app\n"
            "COPY --from=build /app/target/*.jar app.jar\n"
            f"{expose_line}"
            'CMD ["java", "-jar", "app.jar"]\n',
            is_server,
        )

    go_matches = _find_files(context_path, "go.mod")
    if go_matches:
        go_mod = go_matches[0]
        app_dir = go_mod.parent
        rel_dir = app_dir.relative_to(context_path).as_posix()
        sub_prefix = "" if rel_dir == "." else f"{rel_dir}/"
        copy_src = "." if rel_dir == "." else rel_dir
        evidence = _read_text_safe(go_mod)
        for go_file in _find_files(app_dir, "*.go")[:10]:
            evidence += "\n" + _read_text_safe(go_file)
        is_server = bool(_GO_SERVER_RE.search(evidence))
        expose_line = "EXPOSE 8080\n" if is_server else ""
        return (
            "FROM golang:1.24-alpine AS build\n"
            "WORKDIR /app\n"
            f"COPY {sub_prefix}go.* ./\n"
            "RUN go mod download\n"
            f"COPY {copy_src} .\n"
            "RUN go build -o /app/server ./...\n"
            "FROM alpine:3.20\n"
            "WORKDIR /app\n"
            "COPY --from=build /app/server /app/server\n"
            f"{expose_line}"
            'CMD ["/app/server"]\n',
            is_server,
        )

    makefile_matches = _find_files(context_path, "Makefile")
    c_matches = _find_files(context_path, "*.c")
    if c_matches or makefile_matches:
        marker = c_matches[0] if c_matches else makefile_matches[0]
        app_dir = marker.parent
        rel_dir = app_dir.relative_to(context_path).as_posix()
        copy_src = "." if rel_dir == "." else rel_dir
        evidence = "\n".join(_read_text_safe(p) for p in c_matches[:10])
        is_server = bool(_C_SERVER_RE.search(evidence))
        expose_line = "EXPOSE 8080\n" if is_server else ""
        build_step = (
            "RUN if [ -f Makefile ]; then make && "
            "if [ -f app ]; then cp app /out/app; else "
            "gcc -Wall -Wextra $(find . -name '*.c') -o /out/app; fi; "
            "else gcc -Wall -Wextra $(find . -name '*.c') -o /out/app; fi\n"
        )
        return (
            "FROM gcc:14 AS build\n"
            "WORKDIR /app\n"
            "RUN mkdir -p /out\n"
            f"COPY {copy_src} .\n"
            f"{build_step}"
            "FROM debian:bookworm-slim\n"
            "WORKDIR /app\n"
            "COPY --from=build /out/app /app/app\n"
            f"{expose_line}"
            'CMD ["/app/app"]\n',
            is_server,
        )

    html_matches = _find_files(context_path, "*.html")
    if html_matches:
        html_dir = html_matches[0].parent.relative_to(context_path).as_posix()
        copy_src = "." if html_dir == "." else html_dir
        return (
            "FROM nginx:alpine\n"
            f"COPY {copy_src} /usr/share/nginx/html\n"
            "EXPOSE 80\n",
            True,
        )

    if _find_files(context_path, "*.py"):
        return (
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            "COPY . .\n"
            'CMD ["python", "--version"]\n',
            False,
        )

    raise RuntimeError(
        f"Dockerfile not found and project stack could not be auto-detected in {context_path}."
    )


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
        resolved_repo_url = repo_url or str(getattr(self.settings, "github_repo", "") or "").strip()
        github_token = str(getattr(self.settings, "github_token", "") or "").strip()
        container_status, deployed_url = self._deploy_with_docker(
            image_tag,
            container_name,
            build_context,
            port,
            repo_url=resolved_repo_url,
            github_token=github_token,
        )
        return DeploymentArtifact(
            image_tag=image_tag,
            container_status=container_status,
            endpoint_url=deployed_url,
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
    def _clone_repo(repo_url: str, dest: Path, github_token: str = "") -> None:
        git_bin = shutil.which("git")
        if git_bin is None:
            raise RuntimeError("git CLI is not installed or not available on PATH.")
        repo_name = GitHubAdapter(dry_run=True)._parse_repo_name(repo_url)
        clone_url = f"https://github.com/{repo_name}.git"
        cmd = [git_bin]
        if github_token:
            encoded = base64.b64encode(f"x-access-token:{github_token}".encode()).decode("ascii")
            cmd.extend(["-c", f"http.extraheader=AUTHORIZATION: basic {encoded}"])
        cmd.extend(["clone", "--depth", "1", "--branch", "main", clone_url, str(dest)])
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            if github_token:
                detail = detail.replace(github_token, "***")
            raise RuntimeError(f"Failed to clone {clone_url}: {detail}") from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f"Failed to clone {clone_url}: {exc}") from exc

    def _deploy_with_docker(
        self,
        image_tag: str,
        container_name: str,
        build_context: str,
        port: int | None = None,
        *,
        repo_url: str = "",
        github_token: str = "",
    ) -> tuple[str, str]:
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise RuntimeError("Docker CLI is not installed or not available on PATH.")

        temp_ctx = (
            tempfile.TemporaryDirectory(prefix="agentops-deploy-")
            if build_context == "."
            else nullcontext(build_context)
        )
        with temp_ctx as resolved_dir:
            context_path = Path(resolved_dir)
            if build_context == ".":
                self._clone_repo(repo_url, context_path, github_token=github_token)

            dockerfile = context_path / "Dockerfile"
            if dockerfile.is_file():
                dockerfile_text = _read_text_safe(dockerfile)
                is_server = True
            else:
                dockerfile_text, is_server = _detect_and_generate_dockerfile(context_path)
                dockerfile.write_text(dockerfile_text, encoding="utf-8")

            exposed_port = _parse_exposed_port(dockerfile_text) or DEFAULT_DOCKER_PORT

            try:
                subprocess.run(
                    [docker_bin, "build", "-t", image_tag, str(context_path)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if not is_server:
                    return "verified", ""

                subprocess.run(
                    [docker_bin, "rm", "-f", container_name],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                subprocess.run(
                    [
                        docker_bin,
                        "run",
                        "-d",
                        "--name",
                        container_name,
                        "-p",
                        f"{exposed_port}:{exposed_port}",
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

            return "running", f"http://localhost:{exposed_port}"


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
