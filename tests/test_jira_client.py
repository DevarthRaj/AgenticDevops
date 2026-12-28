"""Tests for the thin Jira adapter.

Every test mocks ``integrations.jira_client.JIRA``; no network, no credentials
and no live Jira project is required.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from integrations.jira_client import (
    EPIC_LINK_FIELD,
    JiraAdapter,
    JiraIntegrationError,
    _sanitize_summary,
)
from shared.config import Settings
from shared.schemas import IncidentReport, RiskLevel, UserStory

JIRA_CTOR = "integrations.jira_client.JIRA"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        jira_url="https://example.atlassian.net",
        jira_email="dev@example.com",
        jira_api_token="token",
        jira_project_key="AGOPS",
    )


@pytest.fixture
def jira_mock(mocker):
    """Patched ``jira.JIRA`` constructor; returns the fake client."""
    constructor = mocker.patch(JIRA_CTOR)
    client = constructor.return_value
    client.create_issue.return_value = SimpleNamespace(key="AGOPS-42")
    return client


@pytest.fixture
def adapter(settings: Settings, jira_mock) -> JiraAdapter:
    return JiraAdapter(settings=settings)


def fields_of(jira_mock) -> dict:
    return jira_mock.create_issue.call_args.kwargs["fields"]


# ----------------------------------------------------------------------- client


def test_client_is_built_lazily_with_basic_auth(settings: Settings, mocker) -> None:
    constructor = mocker.patch(JIRA_CTOR)
    constructor.return_value.create_issue.return_value = SimpleNamespace(key="AGOPS-1")

    adapter = JiraAdapter(settings=settings)

    assert adapter._client is None
    constructor.assert_not_called()

    assert adapter.create_epic("Epic", "Body") == "AGOPS-1"
    constructor.assert_called_once_with(
        server="https://example.atlassian.net",
        basic_auth=("dev@example.com", "token"),
    )


def test_missing_credentials_raise_actionable_error() -> None:
    adapter = JiraAdapter(settings=Settings(_env_file=None))

    with pytest.raises(JiraIntegrationError, match="credentials are not configured"):
        adapter.create_epic("Epic", "Body")


# ------------------------------------------------------------------------- epic


def test_create_epic(adapter: JiraAdapter, jira_mock) -> None:
    key = adapter.create_epic("Inventory reservations", "Track stock levels")

    assert key == "AGOPS-42"
    fields = fields_of(jira_mock)
    assert fields["project"] == {"key": "AGOPS"}
    assert fields["summary"] == "Inventory reservations"
    assert fields["description"] == "Track stock levels"
    assert fields["issuetype"] == {"name": "Epic"}
    assert fields["labels"] == ["agentops"]
    assert jira_mock.create_issue.call_args.kwargs["prefetch"] is False


def test_create_epic_falls_back_to_title_when_description_is_blank(
    adapter: JiraAdapter, jira_mock
) -> None:
    adapter.create_epic("Title only", "   ")

    assert fields_of(jira_mock)["description"] == "Title only"


# ------------------------------------------------------------------------ story


def test_create_story_attaches_criteria_risk_and_labels(
    adapter: JiraAdapter, jira_mock
) -> None:
    story = UserStory(
        summary="Reserve stock",
        description="Lock stock for ten minutes",
        acceptance_criteria=["Reservation expires after 10m", "Retry on conflict"],
        risk_level=RiskLevel.MEDIUM,
    )

    key = adapter.create_story(story, epic_key="AGOPS-7")

    assert key == "AGOPS-42"
    fields = fields_of(jira_mock)
    assert fields["issuetype"] == {"name": "Story"}
    assert fields["labels"] == ["agentops", "risk-medium"]
    assert fields[EPIC_LINK_FIELD] == "AGOPS-7"
    assert "Lock stock for ten minutes" in fields["description"]
    assert "h3. Acceptance criteria" in fields["description"]
    assert "* Reservation expires after 10m" in fields["description"]
    assert "*Risk:* medium" in fields["description"]


def test_create_story_without_epic_omits_epic_link(adapter: JiraAdapter, jira_mock) -> None:
    adapter.create_story(UserStory(summary="Standalone story", risk_level=RiskLevel.HIGH))

    fields = fields_of(jira_mock)
    assert EPIC_LINK_FIELD not in fields
    assert fields["labels"] == ["agentops", "risk-high"]


def test_create_story_honours_custom_epic_link_field(settings: Settings, jira_mock) -> None:
    adapter = JiraAdapter(settings=settings, epic_link_field="parent")

    adapter.create_story(UserStory(summary="Team-managed project"), epic_key="AGOPS-9")

    assert fields_of(jira_mock)["parent"] == {"key": "AGOPS-9"}


def test_story_without_criteria_has_no_criteria_heading(
    adapter: JiraAdapter, jira_mock
) -> None:
    adapter.create_story(UserStory(summary="Simple story"))

    assert "Acceptance criteria" not in fields_of(jira_mock)["description"]


# --------------------------------------------------------------------- incident


def test_create_incident_opens_a_bug(adapter: JiraAdapter, jira_mock) -> None:
    incident = IncidentReport(
        alert_name="HighErrorRate",
        severity=RiskLevel.HIGH,
        service_name="inventory-api",
        metric_log_evidence="rate(http_5xx[5m]) = 0.42",
        suggested_remediation="Roll back to the previous image tag",
    )

    key = adapter.create_incident(incident)

    assert key == "AGOPS-42"
    fields = fields_of(jira_mock)
    assert fields["issuetype"] == {"name": "Bug"}
    assert fields["labels"] == ["agentops", "risk-high", "incident"]
    assert fields["summary"] == "[Incident] HighErrorRate - inventory-api"
    assert "*Severity:* high" in fields["description"]
    assert "rate(http_5xx[5m]) = 0.42" in fields["description"]
    assert "Roll back to the previous image tag" in fields["description"]


def test_create_incident_without_service_name(adapter: JiraAdapter, jira_mock) -> None:
    adapter.create_incident(IncidentReport(alert_name="PodCrash", severity=RiskLevel.LOW))

    fields = fields_of(jira_mock)
    assert fields["summary"] == "[Incident] PodCrash"
    assert "*Service:* unknown" in fields["description"]


# ------------------------------------------------------------------- transition


TRANSITIONS = [
    {"id": "11", "name": "To Do", "to": {"name": "To Do"}},
    {"id": "31", "name": "In Progress", "to": {"name": "In Progress"}},
    {"id": "41", "name": "Done", "to": {"name": "Done"}},
]


def test_transition_matches_status_case_insensitively(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.transitions.return_value = TRANSITIONS

    assert adapter.transition_issue("AGOPS-1", "dOnE") is True
    jira_mock.transitions.assert_called_once_with("AGOPS-1")
    jira_mock.transition_issue.assert_called_once_with("AGOPS-1", "41")


def test_transition_matches_destination_name(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.transitions.return_value = [
        {"id": "51", "name": "Finish work", "to": {"name": "Resolved"}}
    ]

    assert adapter.transition_issue("AGOPS-1", "resolved") is True
    jira_mock.transition_issue.assert_called_once_with("AGOPS-1", "51")


def test_transition_ignores_unknown_status(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.transitions.return_value = TRANSITIONS

    assert adapter.transition_issue("AGOPS-1", "Archived") is False
    jira_mock.transition_issue.assert_not_called()


def test_transition_ignores_blank_status(adapter: JiraAdapter, jira_mock) -> None:
    assert adapter.transition_issue("AGOPS-1", "   ") is False
    jira_mock.transitions.assert_not_called()


def test_transition_survives_missing_destination_key(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.transitions.return_value = [{"id": "61", "name": "Close"}]

    assert adapter.transition_issue("AGOPS-1", "close") is True
    jira_mock.transition_issue.assert_called_once_with("AGOPS-1", "61")


# --------------------------------------------------------------------- comment


def test_add_comment_records_gate_audit(adapter: JiraAdapter, jira_mock) -> None:
    assert adapter.add_comment("AGOPS-1", "  Gate 1 approved by Devarth ") is True
    jira_mock.add_comment.assert_called_once_with("AGOPS-1", "Gate 1 approved by Devarth")


def test_blank_comment_is_ignored(adapter: JiraAdapter, jira_mock) -> None:
    assert adapter.add_comment("AGOPS-1", "   ") is False
    jira_mock.add_comment.assert_not_called()


# ------------------------------------------------------------------- dry run


def test_dry_run_returns_synthetic_keys_and_never_calls_jira(mocker, settings: Settings) -> None:
    constructor = mocker.patch(JIRA_CTOR)
    adapter = JiraAdapter(settings=settings, dry_run=True)

    epic = adapter.create_epic("Epic", "Body")
    story = adapter.create_story(UserStory(summary="Story"))
    incident = adapter.create_incident(
        IncidentReport(alert_name="Alert", severity=RiskLevel.MEDIUM)
    )

    assert [epic, story, incident] == ["AGOPS-1001", "AGOPS-1002", "AGOPS-1003"]
    assert adapter.transition_issue("AGOPS-1", "Done") is True
    assert adapter.add_comment("AGOPS-1", "Gate 2 approved") is True
    assert adapter.add_comment("AGOPS-1", "  ") is False
    assert adapter.transition_issue("AGOPS-1", "  ") is False

    constructor.assert_not_called()
    assert adapter._client is None


def test_dry_run_client_access_is_an_error(settings: Settings) -> None:
    adapter = JiraAdapter(settings=settings, dry_run=True)

    with pytest.raises(JiraIntegrationError, match="dry_run"):
        _ = adapter.client


# --------------------------------------------------------------------- errors


def test_create_epic_failure_is_wrapped(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.create_issue.side_effect = RuntimeError("502 Bad Gateway")

    with pytest.raises(JiraIntegrationError, match="create epic") as excinfo:
        adapter.create_epic("Epic", "Body")

    assert isinstance(excinfo.value.__cause__, RuntimeError)


def test_create_story_failure_is_wrapped(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.create_issue.side_effect = RuntimeError("field required")

    with pytest.raises(JiraIntegrationError, match="create story"):
        adapter.create_story(UserStory(summary="Story"))


def test_transition_lookup_failure_is_wrapped(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.transitions.side_effect = RuntimeError("403 Forbidden")

    with pytest.raises(JiraIntegrationError, match="list transitions"):
        adapter.transition_issue("AGOPS-1", "Done")


def test_add_comment_failure_is_wrapped(adapter: JiraAdapter, jira_mock) -> None:
    jira_mock.add_comment.side_effect = RuntimeError("404 Not Found")

    with pytest.raises(JiraIntegrationError, match="add comment"):
        adapter.add_comment("AGOPS-404", "Gate 1 approved")


def test_sanitize_summary_collapses_whitespace_and_truncates() -> None:
    assert _sanitize_summary("  Hello\n\tworld   again  ") == "Hello world again"
    long_text = "word " * 80
    sanitized = _sanitize_summary(long_text)
    assert len(sanitized) <= 250
    assert sanitized.endswith("...")
    assert "\n" not in sanitized


def test_create_epic_and_story_sanitize_long_multiline_summaries(
    adapter: JiraAdapter, jira_mock
) -> None:
    long_epic = "Epic line 1\n" + ("E" * 300)
    adapter.create_epic(long_epic, "Detailed epic steps")
    epic_fields = fields_of(jira_mock)
    assert "\n" not in epic_fields["summary"]
    assert len(epic_fields["summary"]) <= 250
    assert epic_fields["summary"].endswith("...")
    assert long_epic in epic_fields["description"]
    assert "Detailed epic steps" in epic_fields["description"]

    long_story = "Story line 1\n" + ("S" * 300)
    adapter.create_story(UserStory(summary=long_story, description="Short body"))
    story_fields = fields_of(jira_mock)
    assert "\n" not in story_fields["summary"]
    assert len(story_fields["summary"]) <= 250
    assert story_fields["summary"].endswith("...")
    assert long_story in story_fields["description"]
    assert "Short body" in story_fields["description"]

    long_alert = "Alert\n" + ("A" * 300)
    adapter.create_incident(IncidentReport(alert_name=long_alert, severity=RiskLevel.HIGH))
    incident_fields = fields_of(jira_mock)
    assert "\n" not in incident_fields["summary"]
    assert len(incident_fields["summary"]) <= 250
    assert incident_fields["summary"].endswith("...")
    assert long_alert in incident_fields["description"]
