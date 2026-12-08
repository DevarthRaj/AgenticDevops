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
