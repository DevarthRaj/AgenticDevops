from unittest.mock import Mock

import pytest

from agents.plan_agent import PlanAgent
from agents.plan_agent.planner import Intake
from orchestrator.graph import Workflow
from shared.config import Settings
from shared.schemas import PlanArtifact, UserStory


def test_only_the_approved_revision_is_written_to_jira(tmp_path):
    settings = Settings(_env_file=None, sqlite_db_path=str(tmp_path / "review.db"))
    jira = Mock()
    jira.create_epic.return_value = "TEST-1"
    jira.create_story.return_value = "TEST-2"
    workflow = Workflow(settings=settings, planner=PlanAgent(settings=settings, jira=jira))
    try:
        draft = workflow.start("Make a hero section")
        jira.create_epic.assert_not_called()
        jira.create_story.assert_not_called()
        with pytest.raises(ValueError, match="rework before approving"):
            workflow.resume(draft["thread_id"], draft["pending"]["id"], {
                "approved": True, "comments": "Make the button pink",
            })
        jira.create_story.assert_not_called()
        revised = workflow.resume(draft["thread_id"], draft["pending"]["id"], {
            "approved": False, "comments": "Make a footer",
        })
        assert revised["plan"]["user_stories"][0]["summary"] == "Make a footer"
        jira.create_story.assert_not_called()
        approved = workflow.resume(revised["thread_id"], revised["pending"]["id"], {
            "approved": True, "comments": "",
        })
        jira.create_story.assert_called_once()
        assert jira.create_story.call_args.args[0].summary == "Make a footer"
        assert approved["plan"]["user_stories"][0]["jira_key"] == "TEST-2"
    finally:
        workflow.close()


def test_story_keeps_raw_feedback_when_models_omit_it():
    llm = Mock()
    llm.structured.side_effect = [
        Intake(intent="Make a Color button"),
        PlanArtifact(epic_title="Color button", user_stories=[UserStory(
            summary="Add a Color button",
            description="Display the button",
            acceptance_criteria=["Button displays Color"],
        )]),
    ]
    jira = Mock()
    jira.create_epic.return_value = "TEST-1"
    jira.create_story.return_value = "TEST-2"
    agent = PlanAgent(settings=Settings(_env_file=None), llm=llm, jira=jira)
    feedback = "Make the button rainbowcolored"
    draft = agent.plan(
        "Make a button with the tag Color", review_comments=feedback, sync_jira=False
    )

    assert feedback in llm.structured.call_args.args[0]
    jira.create_story.assert_not_called()
    agent.sync_jira(draft)
    story = jira.create_story.call_args.args[0]
    assert story.acceptance_criteria == [
        "Button displays Color", f"Reviewer requirement: {feedback}",
    ]
