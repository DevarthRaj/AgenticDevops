"""Tests for the thin GitHub adapter (offline dry-run and URL parsing)."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integrations.github_client import (
    DEFAULT_DRY_RUN_REPO,
    DRY_RUN_PR_NUMBER,
    GitHubAdapter,
    GithubException,
    GitHubIntegrationError,
)
from shared.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
def adapter(settings: Settings) -> GitHubAdapter:
    return GitHubAdapter(settings=settings, dry_run=True)


# ------------------------------------------------------------------ initialize


def test_dry_run_never_builds_client(adapter: GitHubAdapter) -> None:
    assert adapter.dry_run is True
    assert adapter.client is None


def test_missing_token_falls_back_to_offline_client(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    adapter = GitHubAdapter(settings=settings, dry_run=False)

    assert adapter.client is None
    assert adapter.get_ci_status("feature/demo") == "passed"


def test_env_github_token_fallback_initializes_client(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    calls: list[str] = []

    class FakeGithub:
        def __init__(self, token: str) -> None:
            calls.append(token)

    monkeypatch.setattr("integrations.github_client.Github", FakeGithub)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-env-fallback")

    adapter = GitHubAdapter(settings=settings, dry_run=False)

    assert isinstance(adapter.client, FakeGithub)
    assert calls == ["ghp-env-fallback"]


def test_settings_loads_github_and_docker_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-from-settings")
    monkeypatch.setenv("GITHUB_REPO", "acme/target")
    monkeypatch.setenv("DOCKER_DEPLOY_ENABLED", "true")

    cfg = Settings(_env_file=None)

    assert cfg.github_token == "ghp-from-settings"
    assert cfg.github_repo == "acme/target"
    assert cfg.docker_deploy_enabled is True


# ------------------------------------------------------------ _parse_repo_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://github.com/acme/agentops", "acme/agentops"),
        ("https://github.com/acme/agentops.git", "acme/agentops"),
        ("https://github.com/acme/agentops/", "acme/agentops"),
        ("https://github.com/acme/agentops.git/", "acme/agentops"),
        ("https://www.github.com/my-org/my_repo.v2.git", "my-org/my_repo.v2"),
        ("  https://github.com/acme/agentops.git  ", "acme/agentops"),
        ("acme/agentops", "acme/agentops"),
        ("acme/agentops.git", "acme/agentops"),
        ("acme/agentops/", "acme/agentops"),
        ("  acme/agentops  ", "acme/agentops"),
    ],
)
def test_parse_repo_name_valid_inputs(
    adapter: GitHubAdapter, raw: str, expected: str
) -> None:
    assert adapter._parse_repo_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "just-a-repo",
        "acme/",
        "/agentops",
        "acme/.git",
        "acme/agentops/extra",
        "acme/agent ops",
        "http://github.com/acme/agentops",
        "ftp://github.com/acme/agentops",
        "https://gitlab.com/acme/agentops",
        "https://github.com/",
        "https://github.com/only-owner",
        "https://github.com/acme/agentops/tree/main",
        "https://github.com/acme/agentops?tab=readme",
        "https://github.com/acme/agentops#top",
        "../agentops",
        "acme/..",
    ],
)
def test_parse_repo_name_rejects_invalid_inputs(adapter: GitHubAdapter, raw: str) -> None:
    with pytest.raises(ValueError):
        adapter._parse_repo_name(raw)


# ------------------------------------------------------------- read_repo_files


def test_read_repo_files_dry_run_returns_snapshot(adapter: GitHubAdapter) -> None:
    files = adapter.read_repo_files("https://github.com/acme/agentops")

    assert isinstance(files, dict)
    assert files
    assert all(isinstance(path, str) and isinstance(body, str) for path, body in files.items())
    assert files == adapter.read_repo_files("acme/agentops")


def test_read_repo_files_respects_max_files(adapter: GitHubAdapter) -> None:
    assert len(adapter.read_repo_files(max_files=2)) == 2
    assert adapter.read_repo_files(max_files=0) == {}


def test_read_repo_files_rejects_invalid_explicit_url(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError):
        adapter.read_repo_files("not-a-valid-repo")


# --------------------------------------------------------------- create_branch


def test_create_branch_dry_run_returns_branch_name(adapter: GitHubAdapter) -> None:
    assert (
        adapter.create_branch("  feat/add-healthcheck  ", "https://github.com/acme/agentops")
        == "feat/add-healthcheck"
    )


def test_create_branch_rejects_blank_name(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError, match="branch_name"):
        adapter.create_branch("   ")


def test_create_branch_retries_with_unique_suffix_on_422_already_exists(
    settings: Settings,
) -> None:
    repo = Mock()
    repo.get_git_ref.return_value = SimpleNamespace(object=SimpleNamespace(sha="deadbeef"))
    existing_err = GithubException(422, {"message": "Reference already exists"})
    repo.create_git_ref.side_effect = [existing_err, None]

    adapter = GitHubAdapter(settings=settings, dry_run=False)
    adapter.client = Mock()
    adapter.client.get_repo.return_value = repo

    created = adapter.create_branch("feat/demo", "https://github.com/acme/agentops")

    assert re.fullmatch(r"feat/demo-[0-9a-f]{6}", created)
    assert repo.create_git_ref.call_count == 2
    assert repo.create_git_ref.call_args_list[0].kwargs == {
        "ref": "refs/heads/feat/demo",
        "sha": "deadbeef",
    }
    assert repo.create_git_ref.call_args_list[1].kwargs == {
        "ref": f"refs/heads/{created}",
        "sha": "deadbeef",
    }


def test_create_branch_wraps_other_github_errors_without_retry(settings: Settings) -> None:
    repo = Mock()
    repo.get_git_ref.return_value = SimpleNamespace(object=SimpleNamespace(sha="deadbeef"))
    repo.create_git_ref.side_effect = GithubException(403, {"message": "Forbidden"})

    adapter = GitHubAdapter(settings=settings, dry_run=False)
    adapter.client = Mock()
    adapter.client.get_repo.return_value = repo

    with pytest.raises(GitHubIntegrationError, match="create branch"):
        adapter.create_branch("feat/demo", "https://github.com/acme/agentops")
    assert repo.create_git_ref.call_count == 1


# ---------------------------------------------------------------- commit_files


def test_commit_files_dry_run_is_deterministic_sha(adapter: GitHubAdapter) -> None:
    files = {"app/main.py": "print('hello')\n", "README.md": "# Updated\n"}

    sha_first = adapter.commit_files("feat/demo", files, "Add greeting", "acme/agentops")
    sha_reordered = adapter.commit_files(
        "feat/demo",
        {"README.md": "# Updated\n", "app/main.py": "print('hello')\n"},
        "Add greeting",
        "https://github.com/acme/agentops.git",
    )
    sha_other_message = adapter.commit_files("feat/demo", files, "Other commit", "acme/agentops")

    assert len(sha_first) == 40
    assert int(sha_first, 16) >= 0
    assert sha_first == sha_reordered
    assert sha_first != sha_other_message


def test_commit_files_empty_dict_returns_empty_string(adapter: GitHubAdapter) -> None:
    assert adapter.commit_files("feat/demo", {}, "No-op") == ""


def test_commit_files_rejects_blank_branch(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError, match="branch_name"):
        adapter.commit_files("  ", {"a.py": "x = 1\n"}, "msg")


def test_commit_files_live_uses_single_atomic_git_tree_commit(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    captured_elements: list[dict] = []

    class FakeTreeElement:
        def __init__(self, *, path: str, mode: str, type: str, content: str) -> None:
            record = {"path": path, "mode": mode, "type": type, "content": content}
            captured_elements.append(record)
            self.record = record

    monkeypatch.setattr("integrations.github_client.InputGitTreeElement", FakeTreeElement)

    ref = Mock()
    ref.object = SimpleNamespace(sha="base-sha-123")
    base_commit = SimpleNamespace(tree="base-tree-obj")
    new_commit = SimpleNamespace(sha="new-commit-sha-456")

    repo = Mock()
    repo.get_git_ref.return_value = ref
    repo.get_git_commit.return_value = base_commit
    repo.create_git_tree.return_value = "new-tree-obj"
    repo.create_git_commit.return_value = new_commit

    adapter = GitHubAdapter(settings=settings, dry_run=False)
    adapter.client = Mock()
    adapter.client.get_repo.return_value = repo

    files = {
        "app/main.py": "print('hello')\n",
        ".github/workflows/ci.yml": "name: CI\n",
    }
    sha = adapter.commit_files("feat/atomic", files, "feat: atomic commit", "acme/demo")

    assert sha == "new-commit-sha-456"
    repo.get_git_ref.assert_called_once_with("heads/feat/atomic")
    repo.get_git_commit.assert_called_once_with("base-sha-123")
    assert len(captured_elements) == 2
    assert captured_elements[0] == {
        "path": "app/main.py",
        "mode": "100644",
        "type": "blob",
        "content": "print('hello')\n",
    }
    assert captured_elements[1] == {
        "path": ".github/workflows/ci.yml",
        "mode": "100644",
        "type": "blob",
        "content": "name: CI\n",
    }
    repo.create_git_tree.assert_called_once()
    assert repo.create_git_tree.call_args.kwargs == {"base_tree": "base-tree-obj"}
    repo.create_git_commit.assert_called_once_with(
        "feat: atomic commit", "new-tree-obj", [base_commit]
    )
    ref.edit.assert_called_once_with("new-commit-sha-456")
    repo.get_contents.assert_not_called()
    repo.create_file.assert_not_called()
    repo.update_file.assert_not_called()


# ----------------------------------------------------------- open_pull_request


def test_open_pull_request_dry_run_uses_parsed_repo(adapter: GitHubAdapter) -> None:
    url = adapter.open_pull_request(
        branch_name="feat/demo",
        title="Add demo feature",
        body="Implements approved plan.",
        repo_url="https://github.com/acme/agentops.git",
    )

    assert url == f"https://github.com/acme/agentops/pull/{DRY_RUN_PR_NUMBER}"


def test_open_pull_request_dry_run_defaults_repo(adapter: GitHubAdapter) -> None:
    url = adapter.open_pull_request("feat/demo", "Title", "Body")

    assert url == f"https://github.com/{DEFAULT_DRY_RUN_REPO}/pull/{DRY_RUN_PR_NUMBER}"


def test_open_pull_request_rejects_blank_branch(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError, match="branch_name"):
        adapter.open_pull_request("", "Title", "Body")


# --------------------------------------------------------------- get_ci_status


def test_get_ci_status_dry_run_returns_valid_status(adapter: GitHubAdapter) -> None:
    status = adapter.get_ci_status("feat/demo", "https://github.com/acme/agentops")

    assert status == "passed"
    assert status in {"passed", "failed", "pending"}


def test_get_ci_status_rejects_blank_branch(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError, match="branch_name"):
        adapter.get_ci_status("   ")


# ---------------------------------------------------------- merge_pull_request


def test_merge_pull_request_dry_run_returns_true(adapter: GitHubAdapter) -> None:
    assert adapter.merge_pull_request("feat/demo", "https://github.com/acme/agentops") is True
    assert adapter.merge_pull_request("feat/demo") is True


def test_merge_pull_request_rejects_blank_branch(adapter: GitHubAdapter) -> None:
    with pytest.raises(ValueError, match="branch_name"):
        adapter.merge_pull_request("")
