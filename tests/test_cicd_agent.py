"""Offline unit tests for the Track B CI/CD Agent."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agents.cicd_agent import CicdAgent, cicd_node, deploy_node, merge_node
from integrations.github_client import GitHubAdapter
from shared.config import Settings, get_settings
from shared.interfaces import CicdAgentProtocol
from shared.schemas import DeploymentArtifact, PullRequestArtifact


class StubGitHub(GitHubAdapter):
    """Offline GitHubAdapter stub with scripted CI statuses and merge result."""

    def __init__(
        self,
        ci_statuses: Iterable[str] = ("passed",),
        merge_result: bool = True,
    ) -> None:
        super().__init__(settings=Settings(_env_file=None), dry_run=True)
        self._ci_statuses = list(ci_statuses)
        self.merge_result = merge_result
        self.ci_calls: list[tuple[str, str]] = []
        self.merge_calls: list[tuple[str, str]] = []

    def get_ci_status(self, branch_name: str, repo_url: str = "") -> str:
        self.ci_calls.append((branch_name, repo_url))
        if len(self._ci_statuses) > 1:
            return self._ci_statuses.pop(0)
        return self._ci_statuses[0]

    def merge_pull_request(self, branch_name: str, repo_url: str = "") -> bool:
        self.merge_calls.append((branch_name, repo_url))
        return self.merge_result


def _sample_pr(ci_status: str = "pending") -> PullRequestArtifact:
    return PullRequestArtifact(
        branch_name="feat/AGOPS-101-health-check",
        pr_url="https://github.com/acme/sample-app/pull/101",
        diff_summary="Updated 2 file(s)",
        ci_status=ci_status,
    )


# -------------------------------------------------------------------- protocol


def test_cicd_agent_satisfies_protocol() -> None:
    agent = CicdAgent(dry_run=True)

    assert isinstance(agent, CicdAgentProtocol)


def test_protocol_methods_delegate_to_validate_and_deploy() -> None:
    github = StubGitHub(ci_statuses=["passed"], merge_result=True)
    agent = CicdAgent(github=github, dry_run=True)
    state = {
        "repo_url": "https://github.com/acme/sample-app",
        "pull_request": _sample_pr(),
    }

    pr = agent.run_validation(state)
    deployment = agent.run_deployment(state)

    assert pr.ci_status == "passed"
    assert isinstance(deployment, DeploymentArtifact)
    assert github.ci_calls == [("feat/AGOPS-101-health-check", state["repo_url"])]
    assert github.merge_calls == [("feat/AGOPS-101-health-check", state["repo_url"])]


# -------------------------------------------------------------------- validate


def test_validate_passed_dry_run_checks_once_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = Mock()
    monkeypatch.setattr("agents.cicd_agent.pipeline.time.sleep", sleep_mock)
    github = StubGitHub(ci_statuses=["pending", "passed"])
    agent = CicdAgent(github=github, dry_run=True, poll_interval_seconds=1.0, max_polls=5)

    artifact = agent.validate(
        {"repo_url": "acme/demo", "pr_artifact": _sample_pr().model_dump()}
    )

    assert artifact.ci_status == "pending"
    assert len(github.ci_calls) == 1
    sleep_mock.assert_not_called()


def test_validate_failed_status_in_dry_run() -> None:
    github = StubGitHub(ci_statuses=["failed"])
    agent = CicdAgent(github=github, dry_run=True)

    artifact = agent.validate({"repo_url": "acme/demo", "pr_artifact": _sample_pr()})

    assert artifact.ci_status == "failed"
    assert artifact.branch_name == _sample_pr().branch_name


def test_validate_live_mode_polls_until_terminal_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = Mock()
    monkeypatch.setattr("agents.cicd_agent.pipeline.time.sleep", sleep_mock)
    github = StubGitHub(ci_statuses=["pending", "pending", "passed"])
    agent = CicdAgent(github=github, dry_run=False, poll_interval_seconds=2.5, max_polls=5)

    artifact = agent.validate({"repo_url": "acme/demo", "pr_artifact": _sample_pr()})

    assert artifact.ci_status == "passed"
    assert len(github.ci_calls) == 3
    assert sleep_mock.call_count == 2
    sleep_mock.assert_called_with(2.5)


def test_validate_live_mode_timeout_returns_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = Mock()
    monkeypatch.setattr("agents.cicd_agent.pipeline.time.sleep", sleep_mock)
    github = StubGitHub(ci_statuses=["pending"])
    agent = CicdAgent(github=github, dry_run=False, poll_interval_seconds=0.5, max_polls=3)

    artifact = agent.validate({"repo_url": "acme/demo", "pr_artifact": _sample_pr()})

    assert artifact.ci_status == "pending"
    assert len(github.ci_calls) == 3
    assert sleep_mock.call_count == 2


def test_validate_raises_when_pr_artifact_missing() -> None:
    agent = CicdAgent(dry_run=True)

    with pytest.raises(ValueError, match="pr_artifact"):
        agent.validate({"repo_url": "acme/demo"})


# ------------------------------------------------------------------- cicd_node


def test_cicd_node_passed_leaves_retry_count_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        "agents.cicd_agent.pipeline.get_settings",
        lambda: Settings(_env_file=None),
    )
    state = {
        "repo_url": "https://github.com/acme/demo",
        "pr_artifact": _sample_pr().model_dump(),
        "retry_count": 1,
    }
    result = cicd_node(state)

    artifact = PullRequestArtifact.model_validate(result["pr_artifact"])
    assert artifact.ci_status == "passed"
    assert "retry_count" not in result


def test_cicd_node_failed_increments_retry_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        "agents.cicd_agent.pipeline.get_settings",
        lambda: Settings(_env_file=None),
    )
    monkeypatch.setattr(
        "agents.cicd_agent.pipeline.GitHubAdapter.get_ci_status",
        lambda self, branch_name, repo_url="": "failed",
    )
    result = cicd_node(
        {
            "repo_url": "https://github.com/acme/demo",
            "pr_artifact": _sample_pr().model_dump(),
            "retry_count": 2,
        }
    )

    artifact = PullRequestArtifact.model_validate(result["pr_artifact"])
    assert artifact.ci_status == "failed"
    assert result["retry_count"] == 3


def test_cicd_node_honours_state_dry_run_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-token")
    get_settings.cache_clear()
    captured: list[bool] = []
    original_init = CicdAgent.__init__

    def spy_init(self, *args, **kwargs):
        captured.append(kwargs.get("dry_run", False))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(CicdAgent, "__init__", spy_init)
    try:
        result = cicd_node(
            {
                "dry_run": True,
                "repo_url": "acme/demo",
                "pr_artifact": _sample_pr(),
            }
        )
    finally:
        get_settings.cache_clear()

    assert captured == [True]
    assert PullRequestArtifact.model_validate(result["pr_artifact"]).ci_status == "passed"


# ------------------------------------------------------- deploy & deploy_node


def test_deploy_dry_run_merges_pr_and_returns_deployment_artifact() -> None:
    github = StubGitHub(merge_result=True)
    agent = CicdAgent(github=github, dry_run=True)

    deployment = agent.deploy(
        {
            "repo_url": "https://github.com/Acme/Sample-App.git",
            "pr_artifact": _sample_pr(ci_status="passed"),
        }
    )

    assert isinstance(deployment, DeploymentArtifact)
    assert github.merge_calls == [
        ("feat/AGOPS-101-health-check", "https://github.com/Acme/Sample-App.git")
    ]
    assert deployment.image_tag == "acme/sample-app:feat-agops-101-health-check"
    assert deployment.container_status == "simulated"
    assert deployment.endpoint_url == "http://localhost:8000"


def test_deploy_raises_runtime_error_when_merge_fails() -> None:
    github = StubGitHub(merge_result=False)
    agent = CicdAgent(github=github, dry_run=True)

    with pytest.raises(RuntimeError, match="Failed to merge pull request"):
        agent.deploy({"repo_url": "acme/demo", "pr_artifact": _sample_pr(ci_status="passed")})


def test_deploy_node_returns_deployment_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        "agents.cicd_agent.pipeline.get_settings",
        lambda: Settings(_env_file=None),
    )
    result = deploy_node(
        {
            "repo_url": "https://github.com/acme/demo",
            "pr_artifact": _sample_pr(ci_status="passed").model_dump(),
        }
    )

    assert set(result.keys()) == {"deployment"}
    deployment = DeploymentArtifact.model_validate(result["deployment"])
    assert deployment.image_tag == "acme/demo:feat-agops-101-health-check"
    assert deployment.container_status == "simulated"
    assert deployment.endpoint_url == "http://localhost:8000"


def test_deploy_live_without_docker_flag_skips_container_launch() -> None:
    github = StubGitHub(merge_result=True)
    agent = CicdAgent(
        github=github,
        settings=Settings(_env_file=None, docker_deploy_enabled=False),
        dry_run=False,
    )

    deployment = agent.deploy(
        {"repo_url": "acme/demo", "pr_artifact": _sample_pr(ci_status="passed")}
    )

    assert deployment.container_status == "skipped"
    assert deployment.endpoint_url == ""


def test_deploy_live_with_docker_enabled_runs_build_and_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
    monkeypatch.setattr("agents.cicd_agent.pipeline.shutil.which", lambda name: "/usr/bin/docker")
    run_mock = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("agents.cicd_agent.pipeline.subprocess.run", run_mock)

    github = StubGitHub(merge_result=True)
    agent = CicdAgent(github=github, dry_run=False)
    deployment = agent.deploy(
        {
            "repo_url": "acme/demo",
            "pr_artifact": _sample_pr(ci_status="passed"),
            "docker_deploy": True,
            "repo_path": str(tmp_path),
        }
    )

    assert deployment.container_status == "running"
    assert deployment.endpoint_url == "http://localhost:8000"
    assert run_mock.call_count == 2
    assert run_mock.call_args_list[0].args[0][:3] == ["/usr/bin/docker", "build", "-t"]
    assert run_mock.call_args_list[1].args[0][:3] == ["/usr/bin/docker", "run", "-d"]


def test_merge_and_deploy_release_are_independent() -> None:
    github = StubGitHub(merge_result=True)
    agent = CicdAgent(github=github, dry_run=True)
    state = {"repo_url": "acme/demo", "pr_artifact": _sample_pr(ci_status="passed")}

    merged_pr = agent.merge(state)
    assert isinstance(merged_pr, PullRequestArtifact)
    assert merged_pr.ci_status == "passed"
    assert len(github.merge_calls) == 1

    deployment = agent.deploy_release(state)
    assert isinstance(deployment, DeploymentArtifact)
    assert deployment.container_status == "simulated"
    # deploy_release must NOT call merge_pull_request again.
    assert len(github.merge_calls) == 1


def test_merge_raises_when_github_merge_returns_false() -> None:
    github = StubGitHub(merge_result=False)
    agent = CicdAgent(github=github, dry_run=True)

    with pytest.raises(RuntimeError, match="Failed to merge pull request"):
        agent.merge({"repo_url": "acme/demo", "pr_artifact": _sample_pr(ci_status="passed")})


def test_merge_node_returns_pr_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        "agents.cicd_agent.pipeline.get_settings",
        lambda: Settings(_env_file=None),
    )
    result = merge_node(
        {
            "repo_url": "acme/demo",
            "pr_artifact": _sample_pr(ci_status="passed").model_dump(),
        }
    )

    assert set(result.keys()) == {"pr_artifact"}
    assert PullRequestArtifact.model_validate(result["pr_artifact"]).branch_name == (
        "feat/AGOPS-101-health-check"
    )
