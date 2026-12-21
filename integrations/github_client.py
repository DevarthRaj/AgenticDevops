"""Thin GitHub adapter for Track B (Code and CI/CD agents).

Wraps PyGithub behind a small, dry-run-capable interface for reading repository
files, managing branches, committing changes, opening/merging pull requests,
and checking CI status. Nothing else: no agent logic, no routing, no retries.

Behaviours worth knowing:

* **``dry_run=True``** (or an unset ``github_token``) keeps Track B usable
  offline. No credentials, no network, and no PyGithub client are required;
  every method returns deterministic simulated values so isolated tests and
  local demos stay predictable.
* **Failures are always :class:`GitHubIntegrationError`.** SDK and transport
  exceptions are wrapped so callers handle one integration error type rather
  than vendor-specific exception hierarchies.
* **``Settings`` & environment fallback.** ``github_token`` and ``github_repo``
  are loaded from ``Settings`` (``.env`` via ``pydantic-settings``), and
  ``__init__`` falls back to ``os.environ.get("GITHUB_TOKEN", "")`` when
  ``settings.github_token`` is empty.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import deque
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlparse
from uuid import uuid4

from shared.config import Settings, get_settings

try:
    from github import Github, GithubException
except ImportError:  # pragma: no cover - optional until PyGithub is installed
    Github = None  # type: ignore[assignment]
    GithubException = Exception  # type: ignore[assignment,misc]

__all__ = ["GitHubAdapter", "GitHubIntegrationError"]

DEFAULT_DRY_RUN_REPO = "agentops/sample-app"
DRY_RUN_PR_NUMBER = 101

_VALID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GITHUB_HOSTS = {"github.com", "www.github.com"}
_FAILED_CHECK_CONCLUSIONS = {
    "failure",
    "cancelled",
    "timed_out",
    "action_required",
    "startup_failure",
    "stale",
}
_PASSED_CHECK_CONCLUSIONS = {"success", "skipped", "neutral"}

_DRY_RUN_FILES: dict[str, str] = {
    "README.md": "# Sample App\n\nDeterministic offline repository snapshot.\n",
    "app/__init__.py": "",
    "app/main.py": (
        "def health() -> dict[str, str]:\n"
        '    return {"status": "ok"}\n'
    ),
    "requirements.txt": "fastapi>=0.110.0\n",
}

T = TypeVar("T")


class GitHubIntegrationError(RuntimeError):
    """A GitHub call failed. The original cause is chained as ``__cause__``."""


class GitHubAdapter:
    """Thin, dry-run-capable wrapper over :class:`github.Github`.

    Args:
        settings: Injected settings; falls back to the cached global settings.
        dry_run: When true, all methods return deterministic simulated values
            and never construct a PyGithub client or touch the network.
    """

    def __init__(self, settings: Settings | None = None, dry_run: bool = False) -> None:
        self.settings = settings or get_settings()
        self.dry_run = dry_run

        token = str(getattr(self.settings, "github_token", "") or "").strip()
        if not token:
            token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not self.dry_run and token:
            if Github is None:
                raise GitHubIntegrationError(
                    "PyGithub is not installed. Install it (`pip install PyGithub`) "
                    "or construct GitHubAdapter(dry_run=True)."
                )
            self.client: Any = Github(token)
        else:
            self.client = None

    # ----------------------------------------------------------------- helpers
    @property
    def _is_offline(self) -> bool:
        return self.dry_run or self.client is None

    def _parse_repo_name(self, repo_url: str) -> str:
        """Extract ``owner/repo`` from a GitHub HTTPS URL or shorthand string.

        Raises:
            ValueError: If ``repo_url`` is empty, malformed, uses a non-HTTPS
                scheme, points to a non-GitHub host, or does not contain
                exactly ``owner/repo``.
        """
        raw = (repo_url or "").strip()
        if not raw:
            raise ValueError("Repository URL or 'owner/repo' string must not be empty.")

        if "://" in raw:
            parsed = urlparse(raw)
            if parsed.scheme.lower() != "https":
                raise ValueError(f"Repository URL must use HTTPS: {repo_url!r}")
            hostname = (parsed.hostname or "").lower()
            if hostname not in _GITHUB_HOSTS:
                raise ValueError(f"Repository URL must point to github.com: {repo_url!r}")
            if parsed.query or parsed.fragment:
                raise ValueError(f"Repository URL must not contain query/fragment: {repo_url!r}")
            path = parsed.path
        else:
            if any(ch in raw for ch in ("?", "#", ":")):
                raise ValueError(f"Invalid repository identifier: {repo_url!r}")
            path = raw

        parts = [part for part in path.strip("/").split("/") if part != ""]
        if path.strip("/").count("/") != 1 or len(parts) != 2:
            raise ValueError(
                f"Expected 'owner/repo' or 'https://github.com/owner/repo', got {repo_url!r}"
            )

        owner, repo = parts[0], parts[1].removesuffix(".git")
        if (
            not owner
            or not repo
            or owner in {".", ".."}
            or repo in {".", ".."}
            or not _VALID_SEGMENT_RE.match(owner)
            or not _VALID_SEGMENT_RE.match(repo)
        ):
            raise ValueError(f"Invalid owner/repo name derived from {repo_url!r}")

        return f"{owner}/{repo}"

    def _resolve_repo_name(self, repo_url: str) -> str:
        """Resolve ``repo_url`` or fall back to ``settings.github_repo``."""
        candidate = repo_url.strip() if repo_url else ""
        if not candidate:
            candidate = str(getattr(self.settings, "github_repo", "") or "").strip()
        if not candidate and self._is_offline:
            return DEFAULT_DRY_RUN_REPO
        return self._parse_repo_name(candidate)

    def _request(self, action: str, call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run a PyGithub call, wrapping failures in :class:`GitHubIntegrationError`."""
        try:
            return call(*args, **kwargs)
        except GitHubIntegrationError:
            raise
        except Exception as exc:
            raise GitHubIntegrationError(f"GitHub {action} failed: {exc}") from exc

    @staticmethod
    def _dry_run_sha(repo_name: str, branch_name: str, files: dict[str, str], message: str) -> str:
        """Produce a deterministic 40-character commit SHA for offline runs."""
        digest = hashlib.sha256()
        digest.update(f"{repo_name}\n{branch_name}\n{message}\n".encode())
        for path in sorted(files):
            digest.update(f"{path}\0{files[path]}\0".encode())
        return digest.hexdigest()[:40]

    # -------------------------------------------------------------- operations
    def read_repo_files(
        self,
        repo_url: str = "",
        branch: str = "main",
        max_files: int = 30,
    ) -> dict[str, str]:
        """Read UTF-8 text files from a repository branch up to ``max_files``."""
        repo_name = self._resolve_repo_name(repo_url)
        limit = max(max_files, 0)
        if limit == 0:
            return {}
        if self._is_offline:
            return dict(list(_DRY_RUN_FILES.items())[:limit])

        repo = self._request("get repository", self.client.get_repo, repo_name)
        files: dict[str, str] = {}
        queue: deque[str] = deque([""])

        while queue and len(files) < limit:
            current_path = queue.popleft()
            entries = self._request(
                "list contents", repo.get_contents, current_path, ref=branch
            )
            items = entries if isinstance(entries, list) else [entries]
            for item in items:
                if len(files) >= limit:
                    break
                if item.type == "dir":
                    queue.append(item.path)
                elif item.type == "file":
                    try:
                        files[item.path] = item.decoded_content.decode("utf-8")
                    except (UnicodeDecodeError, AssertionError, ValueError):
                        continue

        return files

    def create_branch(
        self,
        branch_name: str,
        repo_url: str = "",
        base_branch: str = "main",
    ) -> str:
        """Create ``branch_name`` pointing at the head of ``base_branch``."""
        target = branch_name.strip()
        if not target:
            raise ValueError("branch_name must not be empty.")
        repo_name = self._resolve_repo_name(repo_url)
        if self._is_offline:
            return target

        repo = self._request("get repository", self.client.get_repo, repo_name)
        base_ref = self._request(
            "get base branch", repo.get_git_ref, f"heads/{base_branch}"
        )
        try:
            repo.create_git_ref(ref=f"refs/heads/{target}", sha=base_ref.object.sha)
            return target
        except GithubException as exc:
            if (
                getattr(exc, "status", None) != 422
                or "already exists" not in str(exc).lower()
            ):
                raise GitHubIntegrationError(f"GitHub create branch failed: {exc}") from exc
            unique_target = f"{target}-{uuid4().hex[:6]}"
            self._request(
                "create branch",
                repo.create_git_ref,
                ref=f"refs/heads/{unique_target}",
                sha=base_ref.object.sha,
            )
            return unique_target
        except Exception as exc:
            raise GitHubIntegrationError(f"GitHub create branch failed: {exc}") from exc

    def commit_files(
        self,
        branch_name: str,
        files: dict[str, str],
        message: str,
        repo_url: str = "",
    ) -> str:
        """Create or update each file in ``files`` on ``branch_name``.

        Returns:
            The resulting commit SHA, or an empty string when ``files`` is empty.
        """
        target = branch_name.strip()
        if not target:
            raise ValueError("branch_name must not be empty.")
        repo_name = self._resolve_repo_name(repo_url)
        if not files:
            return ""
        if self._is_offline:
            return self._dry_run_sha(repo_name, target, files, message)

        repo = self._request("get repository", self.client.get_repo, repo_name)
        last_sha = ""
        for file_path, content in files.items():
            try:
                existing = repo.get_contents(file_path, ref=target)
            except GithubException as exc:
                if getattr(exc, "status", None) != 404:
                    raise GitHubIntegrationError(
                        f"GitHub get contents failed for {file_path!r}: {exc}"
                    ) from exc
                result = self._request(
                    f"create file {file_path!r}",
                    repo.create_file,
                    path=file_path,
                    message=message,
                    content=content,
                    branch=target,
                )
            else:
                result = self._request(
                    f"update file {file_path!r}",
                    repo.update_file,
                    path=file_path,
                    message=message,
                    content=content,
                    sha=existing.sha,
                    branch=target,
                )
            last_sha = str(result["commit"].sha)

        return last_sha

    def open_pull_request(
        self,
        branch_name: str,
        title: str,
        body: str,
        repo_url: str = "",
        base_branch: str = "main",
    ) -> str:
        """Open a pull request from ``branch_name`` into ``base_branch``."""
        target = branch_name.strip()
        if not target:
            raise ValueError("branch_name must not be empty.")
        repo_name = self._resolve_repo_name(repo_url)
        if self._is_offline:
            return f"https://github.com/{repo_name}/pull/{DRY_RUN_PR_NUMBER}"

        repo = self._request("get repository", self.client.get_repo, repo_name)
        pr = self._request(
            "open pull request",
            repo.create_pull,
            title=title,
            body=body,
            head=target,
            base=base_branch,
        )
        return str(pr.html_url)

    def get_ci_status(self, branch_name: str, repo_url: str = "") -> str:
        """Return aggregated CI status for ``branch_name``.

        Returns:
            One of ``"passed"``, ``"failed"``, or ``"pending"``.
        """
        target = branch_name.strip()
        if not target:
            raise ValueError("branch_name must not be empty.")
        repo_name = self._resolve_repo_name(repo_url)
        if self._is_offline:
            return "passed"

        repo = self._request("get repository", self.client.get_repo, repo_name)
        commit = self._request("get commit", repo.get_commit, target)
        check_runs = list(self._request("list check runs", commit.get_check_runs))
        combined = self._request("get combined status", commit.get_combined_status)

        has_pending = False
        has_passed = False

        for run in check_runs:
            status = str(getattr(run, "status", "") or "").lower()
            conclusion = str(getattr(run, "conclusion", "") or "").lower()
            if status != "completed":
                has_pending = True
            elif conclusion in _FAILED_CHECK_CONCLUSIONS:
                return "failed"
            elif conclusion in _PASSED_CHECK_CONCLUSIONS:
                has_passed = True
            else:
                has_pending = True

        combined_state = str(getattr(combined, "state", "") or "").lower()
        combined_count = int(getattr(combined, "total_count", 0) or 0)
        if combined_state in {"failure", "error"}:
            return "failed"
        if combined_state == "pending" and combined_count > 0:
            has_pending = True
        elif combined_state == "success" and combined_count > 0:
            has_passed = True

        if has_pending or not has_passed:
            return "pending"
        return "passed"

    def merge_pull_request(self, branch_name: str, repo_url: str = "") -> bool:
        """Merge the open pull request whose head branch is ``branch_name``."""
        target = branch_name.strip()
        if not target:
            raise ValueError("branch_name must not be empty.")
        repo_name = self._resolve_repo_name(repo_url)
        if self._is_offline:
            return True

        owner = repo_name.split("/", maxsplit=1)[0]
        repo = self._request("get repository", self.client.get_repo, repo_name)
        pulls = self._request(
            "list pull requests",
            repo.get_pulls,
            state="open",
            head=f"{owner}:{target}",
        )
        pr = next(iter(pulls), None)
        if pr is None:
            return False

        result = self._request("merge pull request", pr.merge)
        return bool(result.merged)
