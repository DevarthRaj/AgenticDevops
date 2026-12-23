from unittest.mock import Mock

from agents.plan_agent.planner import ContextBuilder, PlanAgent
from shared.config import Settings
from shared.interfaces import PlanAgentProtocol
from shared.memory import InMemoryBackend, SharedMemoryClient


def test_ambiguous_intake_defers_jira_until_answered():
    jira = Mock()
    jira.create_epic.return_value = "AGOPS-1"
    jira.create_story.return_value = "AGOPS-2"
    agent = PlanAgent(settings=Settings(_env_file=None), jira=jira)
    assert isinstance(agent, PlanAgentProtocol)
    assert agent.generate_plan("fix it").needs_clarification
    jira.create_epic.assert_not_called()

    plan = agent.generate_plan("fix it", clarifications="Return HTTP 200 from /health")
    assert not plan.needs_clarification
    assert plan.jira_issue_key == "AGOPS-1"
    assert plan.user_stories[0].jira_key == "AGOPS-2"
    jira.create_story.assert_called_once_with(plan.user_stories[0], "AGOPS-1")


def test_context_is_scoped_to_run_and_agent():
    memory = SharedMemoryClient(InMemoryBackend())
    memory.set_context("a", "plan", "fact", {"value": 1})
    memory.set_context("b", "plan", "fact", {"value": 2})
    memory.set_context("a", "code", "fact", {"value": 3})
    assert ContextBuilder(memory).build("a", "plan") == {"fact": {"value": 1}}


def test_offline_plan_reuses_existing_jira_items_on_revision():
    settings = Settings(_env_file=None, agentops_mode="standalone")
    agent = PlanAgent(settings=settings)
    first = agent.plan("Add a health check")
    revised = agent.plan("Add a health check", previous=first, review_comments="Keep it simple")
    assert revised.jira_issue_key == first.jira_issue_key == "AGOPS-1001"
    assert revised.user_stories[0].jira_key == first.user_stories[0].jira_key == "AGOPS-1002"
    assert "Keep it simple" in revised.user_stories[0].description


def test_sync_jira_sanitizes_long_summaries_and_preserves_full_description():
    from shared.schemas import PlanArtifact, UserStory

    long_epic = "Multi-line\n" + ("Epic " * 70)
    long_story = "Story\n" + ("Detail " * 60)
    plan = PlanArtifact(
        epic_title=long_epic,
        implementation_steps=["Step 1"],
        user_stories=[UserStory(summary=long_story, description="Acceptance body")],
    )
    jira = Mock()
    jira.create_epic.return_value = "AGOPS-10"
    jira.create_story.return_value = "AGOPS-11"
    agent = PlanAgent(settings=Settings(_env_file=None), jira=jira)

    synced = agent.sync_jira(plan)

    epic_summary, epic_desc = jira.create_epic.call_args.args
    assert "\n" not in epic_summary
    assert len(epic_summary) <= 250
    assert epic_summary.endswith("...")
    assert long_epic.strip() in epic_desc

    story_arg = jira.create_story.call_args.args[0]
    assert "\n" not in story_arg.summary
    assert len(story_arg.summary) <= 250
    assert story_arg.summary.endswith("...")
    assert long_story.strip() in story_arg.description
    assert "Acceptance body" in story_arg.description
    assert synced.jira_issue_key == "AGOPS-10"
    assert synced.user_stories[0].jira_key == "AGOPS-11"
