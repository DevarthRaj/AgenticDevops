from unittest.mock import Mock

from fastapi.testclient import TestClient

from hitl_dashboard.app import create_app
from orchestrator.graph import Workflow
from shared.config import Settings
from shared.llm_client import LLMError
from shared.schemas import PlanArtifact


def test_dashboard_markup_and_human_review_routes(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "api.db"))
    workflow = Workflow(settings=settings)
    try:
        with TestClient(create_app(workflow)) as client:
            status = client.get("/api/status").json()
            assert status["OpenRouter"] == "offline"
            assert status["Jira"] == "dry-run"
            assert status["Memory"] == "InMemoryBackend"
            html = client.get("/").text
            assert 'id="hitl-popups"' in html
            assert "position: fixed; bottom: 1rem; right: 1rem" in html
            assert all(label in html for label in ("Approve", "Reject", "Submit"))
            assert client.get("/api/runs/missing").status_code == 404
            response = client.post("/api/runs", json={"requirement": "fix it"})
            assert response.status_code == 201
            run = response.json()
            run_id = run["thread_id"]
            assert client.get("/api/runs").json()[0]["thread_id"] == run_id
            url = f"/api/runs/{run_id}/review"
            body = {"pending_id": run["pending"]["id"], "answer": "Add a readiness check"}
            response = client.post(url, json=body)
            assert response.status_code == 200
            assert response.json()["pending"]["gate"] == "gate_1_plan"
            assert client.post(url, json=body).status_code == 409
            assert client.get(f"/api/runs/{run_id}").json() == response.json()
    finally:
        workflow.close()


def test_retry_planning_after_provider_failure_reuses_clarification(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "retry.db"))
    planner = Mock()
    planner.generate_plan.side_effect = [
        PlanArtifact(epic_title="Readiness", clarifying_questions=["Which endpoint?"]),
        LLMError("OpenRouter returned an empty message"),
        PlanArtifact(epic_title="Readiness endpoint"),
    ]
    workflow = Workflow(settings=settings, planner=planner)
    try:
        with TestClient(create_app(workflow)) as client:
            run = client.post("/api/runs", json={"requirement": "Add a probe"}).json()
            base = f"/api/runs/{run['thread_id']}"
            failed = client.post(
                base + "/review",
                json={"pending_id": run["pending"]["id"], "answer": "Use /readiness"},
            )
            assert failed.status_code == 502
            assert "OpenRouter returned an empty message" in failed.json()["detail"]
            interrupted = client.get(base).json()
            assert interrupted["pending"] is None
            assert interrupted["can_retry_planning"] is True

            retried = client.post(base + "/retry-planning")
            assert retried.status_code == 200
            assert retried.json()["pending"]["gate"] == "gate_1_plan"
            assert planner.generate_plan.call_args.args[2] == "Use /readiness"
            assert client.post(base + "/retry-planning").status_code == 409
    finally:
        workflow.close()


def test_service_status_reports_openrouter_live_for_ollama_with_live_planning(tmp_path):
    from hitl_dashboard.app import service_status

    settings = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "ollama.db"),
        openrouter_api_key="ollama",
        openrouter_base_url="http://localhost:11434/v1",
        agentops_live_planning=True,
    )
    workflow = Workflow(settings=settings)
    try:
        status = service_status(workflow)
        assert status["OPENROUTER_API_KEY"] == "configured"
        assert status["OpenRouter"] == "live"
    finally:
        workflow.close()
