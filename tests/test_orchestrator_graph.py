from unittest.mock import Mock

import pytest

from orchestrator.graph import StandaloneDelivery, Workflow
from shared.config import Settings
from shared.schemas import GateType


@pytest.fixture
def workflow(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "test.db"))
    service = Workflow(settings=settings, merge=Mock())
    yield service
    service.close()


def respond(workflow, run, **decision):
    return workflow.resume(
        run["thread_id"], run["pending"]["id"], {"comments": "", **decision}
    )


def test_human_approvals_precede_merge_and_deploy(workflow):
    deploy = Mock(wraps=StandaloneDelivery().run_deployment)
    workflow.cicd.run_deployment = deploy
    run = workflow.start("Add a health endpoint")
    assert run["pending"]["gate"] == GateType.GATE_1_PLAN
    assert run.get("pull_request") is None
    run = respond(workflow, run, approved=True)
    assert run["pending"]["gate"] == GateType.GATE_2_MERGE
    workflow.merge.assert_not_called()
    deploy.assert_not_called()
    run = respond(workflow, run, approved=True)
    assert run["pending"]["gate"] == GateType.GATE_3_DEPLOY
    workflow.merge.assert_called_once()
    deploy.assert_not_called()
    run = respond(workflow, run, approved=True)
    assert run["status"] == "completed"
    assert run["pending"] is None
    deploy.assert_called_once()


def test_clarification_and_rejected_plan_return_to_review(workflow):
    run = workflow.start("fix it")
    assert run["pending"]["questions"]
    run = respond(workflow, run, answer="Return HTTP 200 from /health")
    old = run["pending"]["id"]
    run = respond(workflow, run, approved=False, comments="Keep the endpoint public")
    assert run["pending"]["gate"] == GateType.GATE_1_PLAN
    assert "Keep the endpoint public" in run["plan"]["user_stories"][0]["description"]
    with pytest.raises(ValueError, match="no longer pending"):
        workflow.resume(run["thread_id"], old, {"approved": True})


def test_pending_gate_survives_process_restart(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "restart.db"))
    original = Workflow(settings=settings)
    run = original.start("Add a readiness endpoint")
    original.close()
    restarted = Workflow(settings=settings)
    try:
        assert restarted.get(run["thread_id"])["pending"] == run["pending"]
        run = respond(restarted, run, approved=True)
        assert run["pending"]["gate"] == GateType.GATE_2_MERGE
    finally:
        restarted.close()


def test_build_failure_never_requests_merge(workflow):
    workflow.cicd.run_validation = lambda state: state["pull_request"].model_copy(
        update={"ci_status": "failed"}
    )
    run = respond(workflow, workflow.start("Add a health endpoint"), approved=True)
    assert run["pending"]["gate"] == GateType.GATE_2_MERGE
    assert run["active_gate"] == "pr_merge_approval"
    assert run["pr_artifact"]["ci_status"] == "failed"
    assert run["retry_count"] == workflow.max_retries
    workflow.merge.assert_not_called()

    rejected = respond(workflow, run, approved=False, comments="")
    assert rejected["status"] == "rejected"
    assert rejected["pending"] is None
    workflow.merge.assert_not_called()


def test_gate3_rejection_blocks_deployment(workflow):
    deploy = Mock()
    workflow.cicd.run_deployment = deploy
    run = workflow.start("Add a health endpoint")
    run = respond(workflow, run, approved=True)
    run = respond(workflow, run, approved=True)
    run = respond(workflow, run, approved=False, comments="Wait for release window")
    assert run["status"] == "rejected"
    assert run["pending"] is None
    deploy.assert_not_called()
