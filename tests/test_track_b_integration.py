"""End-to-end offline integration tests for Track B wired into the orchestrator graph."""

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


def test_happy_path_runs_real_track_b_nodes_end_to_end(tmp_path) -> None:
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "happy.db"))
    workflow = Workflow(settings=settings)
    try:
        run = workflow.start(
            "Add health endpoint",
            repo_url="https://github.com/acme/sample-app.git",
        )
        assert run["pending"]["gate"] == GateType.GATE_1_PLAN
        assert run["repo_url"] == "https://github.com/acme/sample-app.git"
        assert run["dry_run"] is True
        assert run.get("pr_artifact") is None

        # Approve Gate 1 -> runs real code_node and cicd_node ("passed") -> pauses at Gate 2.
        run = _respond(workflow, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_2_MERGE
        pr_artifact = PullRequestArtifact.model_validate(run["pr_artifact"])
        pull_request = PullRequestArtifact.model_validate(run["pull_request"])
        assert pr_artifact == pull_request
        assert pr_artifact.ci_status == "passed"
        assert pr_artifact.pr_url == "https://github.com/acme/sample-app/pull/101"
        assert pr_artifact.branch_name.startswith("feat/")

        # Approve Gate 2 -> merge -> pauses at Gate 3.
        run = _respond(workflow, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_3_DEPLOY
        assert run.get("deployment") is None

        # Approve Gate 3 -> runs real deploy_node -> monitor -> END.
        run = _respond(workflow, run, approved=True)
        assert run["status"] == WorkflowStatus.COMPLETED
        assert run["pending"] is None
        deployment = DeploymentArtifact.model_validate(run["deployment"])
        assert deployment.image_tag.startswith("acme/sample-app:")
        assert deployment.container_status == "simulated"
        assert deployment.endpoint_url == "http://localhost:8000"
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
    monkeypatch.setattr("orchestrator.graph.deploy_node", deploy_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "recover.db"))
    workflow = Workflow(settings=settings, max_retries=3)
    try:
        run = workflow.start("Build a Go health API", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)

        assert code_calls == [0, 1, 2]
        assert run["retry_count"] == 2
        assert run["pending"]["gate"] == GateType.GATE_2_MERGE
        assert run["pr_artifact"]["ci_status"] == "passed"
        assert run["error"] is None

        run = _respond(workflow, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_3_DEPLOY
        run = _respond(workflow, run, approved=True)

        assert run["status"] == WorkflowStatus.COMPLETED
        deploy_spy.assert_called_once()
        assert run["deployment"]["image_tag"] == "acme/demo:feat-attempt-3"
    finally:
        workflow.close()


def test_retry_loop_stops_at_max_retries_without_infinite_loop(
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

    deploy_spy = Mock()
    merge_spy = Mock()
    monkeypatch.setattr("orchestrator.graph.code_node", fake_code_node)
    monkeypatch.setattr("orchestrator.graph.cicd_node", fake_cicd_node)
    monkeypatch.setattr("orchestrator.graph.deploy_node", deploy_spy)

    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "exhausted.db"))
    workflow = Workflow(settings=settings, merge=merge_spy, max_retries=3)
    try:
        run = workflow.start("Add failing feature", repo_url="acme/demo")
        run = _respond(workflow, run, approved=True)

        assert code_calls == 3
        assert run["retry_count"] == 3
        assert run["status"] == WorkflowStatus.FAILED
        assert run["pending"] is None
        assert run["pr_artifact"]["ci_status"] == "failed"
        merge_spy.assert_not_called()
        deploy_spy.assert_not_called()
    finally:
        workflow.close()


def test_dashboard_accepts_optional_repo_url(tmp_path) -> None:
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "dash.db"))
    workflow = Workflow(settings=settings)
    try:
        with TestClient(create_app(workflow)) as client:
            html = client.get("/").text
            assert 'id="repo-url"' in html

            without_repo = client.post("/api/runs", json={"requirement": "Add metrics"})
            assert without_repo.status_code == 201
            assert without_repo.json()["repo_url"] == ""

            with_repo = client.post(
                "/api/runs",
                json={
                    "requirement": "Add readiness probe",
                    "repo_url": "https://github.com/acme/demo",
                },
            )
            assert with_repo.status_code == 201
            assert with_repo.json()["repo_url"] == "https://github.com/acme/demo"

            ops = client.get("/api/operations").json()
            assert ops["agents"]["code"] == ["Wired", "CodeAgent"]
            assert ops["agents"]["cicd"] == ["Wired", "CicdAgent"]
    finally:
        workflow.close()
