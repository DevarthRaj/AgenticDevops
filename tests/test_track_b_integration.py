"""End-to-end offline integration tests for Track B two-gate orchestrator flow."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from hitl_dashboard.app import create_app
from orchestrator.graph import Workflow
from shared.config import Settings
from shared.schemas import DeploymentArtifact, GateType, PullRequestArtifact, WorkflowStatus


def _respond(workflow: Workflow, run: dict, **decision: object) -> dict:
    return workflow.resume(
        run["thread_id"], run["pending"]["id"], {"comments": "", **decision}
    )


def _pr_dict(branch: str, ci_status: str) -> dict:
    return PullRequestArtifact(
        branch_name=branch,
        pr_url="https://github.com/acme/sample-app/pull/101",
        diff_summary="Updated 2 file(s)",
        ci_status=ci_status,
    ).model_dump()


def test_two_gate_happy_path_runs_real_track_b_nodes_end_to_end(tmp_path) -> None:
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "happy.db"))
    workflow = Workflow(settings=settings)
    try:
        run = workflow.start(
            "Add health endpoint",
            repo_url="https://github.com/acme/sample-app.git",
        )
        assert run["pending"]["gate"] == GateType.GATE_1_PLAN
        assert run["active_gate"] == "plan_approval"
        assert run["repo_url"] == "https://github.com/acme/sample-app.git"
        assert run["dry_run"] is True
        assert run.get("pr_artifact") is None

        # Approve plan -> code_node -> cicd_node ("passed") -> pr_merge_approval.
        run = _respond(workflow, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_2_MERGE
        assert run["active_gate"] == "pr_merge_approval"
        pr_artifact = PullRequestArtifact.model_validate(run["pr_artifact"])
        pull_request = PullRequestArtifact.model_validate(run["pull_request"])
        assert pr_artifact == pull_request
        assert pr_artifact.ci_status == "passed"
        assert pr_artifact.pr_url == "https://github.com/acme/sample-app/pull/101"
        assert pr_artifact.branch_name.startswith("feat/")
        assert run.get("deployment") is None

        # Approve PR merge -> merge_node -> deployment_approval (not yet deployed).
        run = _respond(workflow, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_3_DEPLOY
        assert run["active_gate"] == "deployment_approval"
        assert run.get("deployment") is None

        # Approve deployment -> deploy_node -> monitor -> END.
        run = _respond(workflow, run, approved=True)
        assert run["status"] == WorkflowStatus.COMPLETED
        assert run["pending"] is None
        assert run["active_gate"] is None
        deployment = DeploymentArtifact.model_validate(run["deployment"])
        assert deployment.image_tag.startswith("acme/sample-app:")
        assert deployment.container_status == "simulated"
        assert deployment.endpoint_url == "http://localhost:8000"
    finally:
        workflow.close()


def test_gate2_deployment_rejection_leaves_pr_merged_without_deploying(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def fake_code_node(state: dict) -> dict:
        events.append("code")
        return {"pr_artifact": _pr_dict("feat/merge-only", "pending")}

    def fake_cicd_node(state: dict) -> dict:
        events.append("cicd")
        return {"pr_artifact": _pr_dict("feat/merge-only", "passed")}

    def fake_merge_node(state: dict) -> dict:
        events.append("merge")
        return {"pr_artifact": _pr_dict("feat/merge-only", "passed")}

    deploy_spy = Mock()
    monkeypatch.setattr("orchestrator.graph.code_node", fake_code_node)
    monkeypatch.setattr("orchestrator.graph.cicd_node", fake_cicd_node)
    monkeypatch.setattr("orchestrator.graph.merge_node", fake_merge_node)
    monkeypatch.setattr("orchestrator.graph.deploy_node", deploy_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "reject_deploy.db"))
    workflow = Workflow(settings=settings)
    try:
        run = workflow.start("Add metrics endpoint", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)  # approve plan
        assert run["active_gate"] == "pr_merge_approval"

        run = _respond(workflow, run, approved=True)  # approve PR merge
        assert run["active_gate"] == "deployment_approval"
        assert events == ["code", "cicd", "merge"]
        deploy_spy.assert_not_called()

        run = _respond(workflow, run, approved=False, comments="Hold deployment")
        assert run["status"] == WorkflowStatus.REJECTED
        assert run["pending"] is None
        assert run["active_gate"] is None
        assert run.get("deployment") is None
        assert events == ["code", "cicd", "merge"]
        deploy_spy.assert_not_called()
    finally:
        workflow.close()


def test_pr_merge_rejection_routes_to_code_with_feedback_or_end_without(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_calls = 0

    def fake_code_node(state: dict) -> dict:
        nonlocal code_calls
        code_calls += 1
        return {"pr_artifact": _pr_dict(f"feat/rev-{code_calls}", "pending")}

    def fake_cicd_node(state: dict) -> dict:
        pr = PullRequestArtifact.model_validate(state["pr_artifact"]).model_copy(
            update={"ci_status": "passed"}
        )
        return {"pr_artifact": pr.model_dump()}

    merge_spy = Mock()
    monkeypatch.setattr("orchestrator.graph.code_node", fake_code_node)
    monkeypatch.setattr("orchestrator.graph.cicd_node", fake_cicd_node)
    monkeypatch.setattr("orchestrator.graph.merge_node", merge_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "merge_reject.db"))
    workflow = Workflow(settings=settings)
    try:
        run = workflow.start("Add audit header", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)  # plan approved -> attempt 1
        assert code_calls == 1
        assert run["active_gate"] == "pr_merge_approval"

        # Reject with feedback -> loops back to code_node.
        run = _respond(workflow, run, approved=False, comments="Rename header to X-Audit-Id")
        assert code_calls == 2
        assert run["active_gate"] == "pr_merge_approval"
        merge_spy.assert_not_called()

        # Reject without feedback -> terminates cleanly without merging.
        run = _respond(workflow, run, approved=False, comments="")
        assert run["status"] == WorkflowStatus.REJECTED
        assert run["pending"] is None
        assert code_calls == 2
        merge_spy.assert_not_called()
    finally:
        workflow.close()


def test_retry_loop_recovers_when_ci_passes_before_max_retries(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_calls: list[int] = []
    ci_results = iter(["failed", "failed", "passed"])

    def fake_code_node(state: dict) -> dict:
        code_calls.append(int(state.get("retry_count", 0) or 0))
        return {"pr_artifact": _pr_dict(f"feat/attempt-{len(code_calls)}", "pending")}

    def fake_cicd_node(state: dict) -> dict:
        status = next(ci_results)
        pr = PullRequestArtifact.model_validate(state["pr_artifact"]).model_copy(
            update={"ci_status": status}
        )
        update: dict = {"pr_artifact": pr.model_dump()}
        if status == "failed":
            update["retry_count"] = int(state.get("retry_count", 0) or 0) + 1
        return update

    merge_spy = Mock(return_value={"pr_artifact": _pr_dict("feat/attempt-3", "passed")})
    deploy_spy = Mock(
        return_value={
            "deployment": DeploymentArtifact(
                image_tag="acme/demo:feat-attempt-3",
                container_status="simulated",
                endpoint_url="http://localhost:8000",
            ).model_dump()
        }
    )

    monkeypatch.setattr("orchestrator.graph.code_node", fake_code_node)
    monkeypatch.setattr("orchestrator.graph.cicd_node", fake_cicd_node)
    monkeypatch.setattr("orchestrator.graph.merge_node", merge_spy)
    monkeypatch.setattr("orchestrator.graph.deploy_node", deploy_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "recover.db"))
    workflow = Workflow(settings=settings, max_retries=3)
    try:
        run = workflow.start("Build a Go health API", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)

        assert code_calls == [0, 1, 2]
        assert run["retry_count"] == 2
        assert run["active_gate"] == "pr_merge_approval"
        assert run["pr_artifact"]["ci_status"] == "passed"
        assert run["error"] is None
        merge_spy.assert_not_called()

        run = _respond(workflow, run, approved=True)
        merge_spy.assert_called_once()
        deploy_spy.assert_not_called()
        assert run["active_gate"] == "deployment_approval"

        run = _respond(workflow, run, approved=True)
        assert run["status"] == WorkflowStatus.COMPLETED
        deploy_spy.assert_called_once()
        assert run["deployment"]["image_tag"] == "acme/demo:feat-attempt-3"
    finally:
        workflow.close()


def test_retry_loop_escalates_to_pr_merge_approval_at_max_retries(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_calls = 0

    def fake_code_node(state: dict) -> dict:
        nonlocal code_calls
        code_calls += 1
        return {"pr_artifact": _pr_dict(f"feat/fail-{code_calls}", "pending")}

    def fake_cicd_node(state: dict) -> dict:
        pr = PullRequestArtifact.model_validate(state["pr_artifact"]).model_copy(
            update={"ci_status": "failed"}
        )
        return {
            "pr_artifact": pr.model_dump(),
            "retry_count": int(state.get("retry_count", 0) or 0) + 1,
        }

    merge_spy = Mock()
    deploy_spy = Mock()
    monkeypatch.setattr("orchestrator.graph.code_node", fake_code_node)
    monkeypatch.setattr("orchestrator.graph.cicd_node", fake_cicd_node)
    monkeypatch.setattr("orchestrator.graph.merge_node", merge_spy)
    monkeypatch.setattr("orchestrator.graph.deploy_node", deploy_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "exhausted.db"))
    workflow = Workflow(settings=settings, max_retries=3)
    try:
        run = workflow.start("Add failing feature", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)

        assert code_calls == 3
        assert run["retry_count"] == 3
        assert run["status"] == WorkflowStatus.WAITING_GATE_2
        assert run["pending"]["gate"] == GateType.GATE_2_MERGE
        assert run["active_gate"] == "pr_merge_approval"
        assert run["pr_artifact"]["ci_status"] == "failed"
        assert "human PR merge approval required" in run["error"]
        merge_spy.assert_not_called()
        deploy_spy.assert_not_called()
    finally:
        workflow.close()


def test_dashboard_displays_active_gates_and_optional_repo_url(tmp_path) -> None:
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "dash.db"))
    workflow = Workflow(settings=settings)
    try:
        with TestClient(create_app(workflow)) as client:
            html = client.get("/").text
            assert 'id="repo-url"' in html
            for label in ("plan_approval", "pr_merge_approval", "deployment_approval"):
                assert label in html

            without_repo = client.post("/api/runs", json={"requirement": "Add metrics"})
            assert without_repo.status_code == 201
            assert without_repo.json()["repo_url"] == ""
            assert without_repo.json()["active_gate"] == "plan_approval"

            with_repo = client.post(
                "/api/runs",
                json={
                    "requirement": "Add readiness probe",
                    "repo_url": "https://github.com/acme/demo",
                },
            )
            assert with_repo.status_code == 201
            run = with_repo.json()
            assert run["repo_url"] == "https://github.com/acme/demo"
            assert run["active_gate"] == "plan_approval"

            url = f"/api/runs/{run['thread_id']}/review"
            run = client.post(
                url, json={"pending_id": run["pending"]["id"], "approved": True}
            ).json()
            assert run["active_gate"] == "pr_merge_approval"

            run = client.post(
                url, json={"pending_id": run["pending"]["id"], "approved": True}
            ).json()
            assert run["active_gate"] == "deployment_approval"

            ops = client.get("/api/operations").json()
            assert ops["agents"]["code"] == ["Wired", "CodeAgent"]
            assert ops["agents"]["cicd"] == ["Wired", "CicdAgent"]
    finally:
        workflow.close()


def test_workflow_disables_dry_run_when_github_token_configured(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("integrations.github_client.Github", lambda token: Mock(token=token))
    live_settings = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "live.db"),
        github_token="ghp-test-live",
        agentops_mode="standalone",
    )
    workflow = Workflow(settings=live_settings)
    try:
        assert workflow.coder.dry_run is False
        assert workflow.cicd.dry_run is False

        with TestClient(create_app(workflow)) as client:
            live_run = client.post("/api/runs", json={"requirement": "Add health endpoint"})
            assert live_run.status_code == 201
            assert live_run.json()["dry_run"] is False

            forced_dry_run = client.post(
                "/api/runs",
                json={"requirement": "Add health endpoint", "dry_run": True},
            )
            assert forced_dry_run.status_code == 201
            assert forced_dry_run.json()["dry_run"] is True
    finally:
        workflow.close()


def test_build_workflow_attaches_openrouter_client_to_coder_when_live_planning_enabled(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hitl_dashboard.app import _build_workflow

    monkeypatch.setenv("AGENTOPS_LIVE_PLANNING", "1")
    monkeypatch.setattr("integrations.github_client.Github", lambda token: Mock(token=token))
    fake_settings = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "live_build.db"),
        openrouter_api_key="sk-or-test-key",
        jira_url="https://example.atlassian.net",
        jira_email="dev@example.com",
        jira_api_token="jira-token",
        github_token="ghp-test-live",
        agentops_mode="standalone",
    )
    monkeypatch.setattr("hitl_dashboard.app.get_settings", lambda: fake_settings)
    monkeypatch.setattr("hitl_dashboard.app.JiraAdapter", lambda **kwargs: Mock(dry_run=False))

    workflow = _build_workflow()
    try:
        assert workflow.coder.dry_run is False
        assert workflow.cicd.dry_run is False
        assert workflow.coder._llm is not None
        assert workflow.coder.llm is workflow.planner.llm
    finally:
        workflow.close()


def test_build_workflow_live_planning_without_github_token_does_not_crash(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hitl_dashboard.app import _build_workflow

    monkeypatch.setenv("AGENTOPS_LIVE_PLANNING", "1")
    fake_settings = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "live_plan_offline_gh.db"),
        openrouter_api_key="sk-or-test-key",
        jira_url="https://example.atlassian.net",
        jira_email="dev@example.com",
        jira_api_token="jira-token",
        github_token="",
        agentops_mode="standalone",
    )
    monkeypatch.setattr("hitl_dashboard.app.get_settings", lambda: fake_settings)
    monkeypatch.setattr("hitl_dashboard.app.JiraAdapter", lambda **kwargs: Mock(dry_run=False))

    workflow = _build_workflow()
    try:
        assert workflow.coder.dry_run is True
        assert workflow.cicd.dry_run is True
        assert workflow.coder._llm is workflow.planner.llm
    finally:
        workflow.close()


def test_workflow_code_uses_attached_llm_when_not_dry_run(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.code_agent.coder import GeneratedCodePlan

    monkeypatch.setattr("integrations.github_client.Github", lambda token: Mock(token=token))
    fake_github = Mock()
    fake_github.read_repo_files.return_value = {"app/main.py": "print('ok')\n"}
    fake_github.create_branch.return_value = "feat/live-branch"
    fake_github.commit_files.return_value = "abcdef1234567890"
    fake_github.open_pull_request.return_value = "https://github.com/acme/demo/pull/42"

    fake_llm = Mock()
    fake_llm.structured.return_value = GeneratedCodePlan(
        branch_name="feat/live-branch",
        commit_message="feat: live change",
        pr_title="Live PR",
        pr_body="Generated via OpenRouter",
        files={"app/main.py": "print('live')\n"},
        ci_workflow_yaml="name: CI\non: [push]\njobs: {}\n",
    )

    live_settings = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "live_code.db"),
        github_token="ghp-test-live",
        agentops_mode="standalone",
    )
    workflow = Workflow(settings=live_settings)
    try:
        workflow.coder.github = fake_github
        workflow.coder.llm = fake_llm
        code_node_spy = Mock()
        monkeypatch.setattr("orchestrator.graph.code_node", code_node_spy)

        result = workflow._code(
            {
                "thread_id": "t-live",
                "requirement": "Update greeting",
                "repo_url": "https://github.com/acme/demo",
                "dry_run": False,
                "plan": None,
            }
        )
        fake_llm.structured.assert_called_once()
        code_node_spy.assert_not_called()
        assert result["pr_artifact"]["pr_url"] == "https://github.com/acme/demo/pull/42"
    finally:
        workflow.close()
