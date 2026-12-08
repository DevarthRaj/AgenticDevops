from fastapi.testclient import TestClient

from hitl_dashboard.app import create_app
from orchestrator.graph import Workflow
from shared.config import Settings


def test_dashboard_markup_and_human_review_routes(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "api.db"))
    workflow = Workflow(settings=settings)
    try:
        with TestClient(create_app(workflow)) as client:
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
