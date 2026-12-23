"""Thin Jira adapter (spec Section 5.2.7).

Translates AgentOps artifacts into Jira issues and back. Nothing else: no
routing, no retries, no business rules. The Plan Agent owns the planning, this
module only talks HTTP to Jira.

Three behaviours worth knowing:

* **``dry_run=True``** keeps the whole demo usable offline. No credentials, no
  network, no SDK client ever constructed; the adapter hands back plausible
  issue keys (``AGOPS-1001``, ``AGOPS-1002``, ...) so the orchestrator, the
  HITL dashboard and the Jira links all look real in a viva.
* **Failures are always :class:`JiraIntegrationError`.** Callers never see
  ``JIRAError`` / ``requests`` exceptions, so Track A can treat Jira as one
  failure mode ("integration down") instead of a dozen.
* **Epic linkage is configurable.** Classic projects use ``customfield_10014``
  (Epic Link); team-managed projects use ``parent``. Pass ``epic_link_field=``
  rather than editing this file.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from jira import JIRA

from shared.config import Settings, get_settings
from shared.schemas import IncidentReport, RiskLevel, UserStory

__all__ = ["EPIC_LINK_FIELD", "JiraAdapter", "JiraIntegrationError", "_sanitize_summary"]

#: Field that links a Story to its Epic on classic (company-managed) projects.
EPIC_LINK_FIELD = "customfield_10014"

AGENTOPS_LABEL = "agentops"
INCIDENT_LABEL = "incident"
JIRA_SUMMARY_MAX_LEN = 250

#: First synthetic key handed out in dry-run mode (AGOPS-1001, AGOPS-1002, ...).
DRY_RUN_KEY_BASE = 1000

T = TypeVar("T")


def _sanitize_summary(text: str, max_len: int = JIRA_SUMMARY_MAX_LEN) -> str:
    """Collapse whitespace/newlines and truncate cleanly to ``max_len`` chars."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


class JiraIntegrationError(RuntimeError):
    """A Jira call failed. The cause is chained as ``__cause__``."""


class JiraAdapter:
    """Thin, dry-run-capable wrapper over :class:`jira.JIRA`.

    Args:
        settings: Injected settings; falls back to the cached global settings.
        dry_run: When true, writes return synthetic keys and never touch Jira.
        client: Pre-built ``jira.JIRA`` instance (used by tests).
        epic_link_field: Epic-link field name for the target Jira flavour.
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        dry_run: bool = False,
        client: Any | None = None,
        epic_link_field: str = EPIC_LINK_FIELD,
    ) -> None:
        self.settings = settings or get_settings()
        self.dry_run = dry_run
        self.epic_link_field = epic_link_field
        self._client = client
        self._dry_run_seq = 0

    # ------------------------------------------------------------------ client
    @property
    def project_key(self) -> str:
        return self.settings.jira_project_key

    @property
    def client(self) -> Any:
        """Lazily build the SDK client, so imports and dry runs cost nothing."""
        if self._client is None:
            if self.dry_run:
                raise JiraIntegrationError("dry_run mode never builds a Jira client")
            if not self.settings.jira_configured:
                raise JiraIntegrationError(
                    "Jira credentials are not configured (JIRA_URL, JIRA_EMAIL, "
                    "JIRA_API_TOKEN). Set them in .env, or construct "
                    "JiraAdapter(dry_run=True)."
                )
            self._client = JIRA(
                server=self.settings.jira_url,
                basic_auth=(self.settings.jira_email, self.settings.jira_api_token),
            )
        return self._client

    # ------------------------------------------------------------------ writes
    def create_epic(self, title: str, description: str) -> str:
        """Create an Epic and return its issue key."""
        if self.dry_run:
            return self._next_dry_run_key()

        full_title = title.strip()
        body = description.strip()
        if not body:
            epic_description = full_title
        elif len(" ".join(full_title.split())) > JIRA_SUMMARY_MAX_LEN and full_title not in body:
            epic_description = f"{full_title}\n\n{body}"
        else:
            epic_description = body

        fields = {
            "project": {"key": self.project_key},
            "summary": _sanitize_summary(title),
            "description": epic_description,
            "issuetype": {"name": "Epic"},
            "labels": [AGENTOPS_LABEL],
        }
        issue = self._request(
            "create epic", self.client.create_issue, fields=fields, prefetch=False
        )
        return str(issue.key)

    def create_story(self, story: UserStory, epic_key: str | None = None) -> str:
        """Create a Story under ``epic_key`` with criteria, risk and agent labels."""
        if self.dry_run:
            return self._next_dry_run_key()

        fields: dict[str, Any] = {
            "project": {"key": self.project_key},
            "summary": _sanitize_summary(story.summary),
            "description": self._story_description(story),
            "issuetype": {"name": "Story"},
            "labels": self._labels(story.risk_level),
        }
        if epic_key:
            fields[self.epic_link_field] = (
                {"key": epic_key} if self.epic_link_field == "parent" else epic_key
            )

        issue = self._request(
            "create story", self.client.create_issue, fields=fields, prefetch=False
        )
        return str(issue.key)

    def create_incident(self, incident: IncidentReport) -> str:
        """Open a Bug for a monitored anomaly and return its issue key."""
        if self.dry_run:
            return self._next_dry_run_key()

        labels = [*self._labels(incident.severity), INCIDENT_LABEL]
        raw_summary = self._incident_summary(incident)
        inc_description = self._incident_description(incident)
        if (
            len(" ".join(raw_summary.split())) > JIRA_SUMMARY_MAX_LEN
            and raw_summary not in inc_description
        ):
            inc_description = f"{raw_summary}\n\n{inc_description}"
        fields = {
            "project": {"key": self.project_key},
            "summary": _sanitize_summary(raw_summary),
            "description": inc_description,
            "issuetype": {"name": "Bug"},
            "labels": labels,
        }
        issue = self._request(
            "create incident", self.client.create_issue, fields=fields, prefetch=False
        )
        return str(issue.key)

    def transition_issue(self, issue_key: str, target_status: str) -> bool:
        """Move an issue to ``target_status`` (case-insensitive).

        Returns:
            True when a matching transition was applied, False when the issue
            has no transition to that status. A missing transition is a normal
            outcome (a human may already have moved the ticket), not an error.
        """
        target = target_status.strip()
        if not target:
            return False
        if self.dry_run:
            return True

        transitions = self._request(
            "list transitions", self.client.transitions, issue_key
        )
        match = self._find_transition(transitions, target)
        if match is None:
            return False

        self._request(
            "transition issue",
            self.client.transition_issue,
            issue_key,
            str(match["id"]),
        )
        return True

    def add_comment(self, issue_key: str, comment: str) -> bool:
        """Append an audit comment (human gate approvals/rejections)."""
        body = comment.strip()
        if not body:
            return False
        if self.dry_run:
            return True

        self._request("add comment", self.client.add_comment, issue_key, body)
        return True

    # --------------------------------------------------------------- internals
    def _request(self, action: str, call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run a call, converting every SDK/transport failure into one error type."""
        try:
            return call(*args, **kwargs)
        except JiraIntegrationError:
            raise
        except Exception as exc:
            raise JiraIntegrationError(f"Jira {action} failed: {exc}") from exc

    def _next_dry_run_key(self) -> str:
        self._dry_run_seq += 1
        return f"{self.project_key}-{DRY_RUN_KEY_BASE + self._dry_run_seq}"

    @staticmethod
    def _labels(risk: RiskLevel) -> list[str]:
        return [AGENTOPS_LABEL, f"risk-{risk.value.lower()}"]

    @staticmethod
    def _find_transition(transitions: Any, target: str) -> dict[str, Any] | None:
        """Match the target status against transition names and destinations."""
        wanted = target.lower()
        for transition in transitions or []:
            name = str(transition.get("name", "")).strip().lower()
            destination = str((transition.get("to") or {}).get("name", "")).strip().lower()
            if wanted in {name, destination}:
                return transition
        return None

    @staticmethod
    def _story_description(story: UserStory) -> str:
        raw_summary = story.summary.strip()
        raw_desc = story.description.strip()
        if not raw_desc:
            lines = [raw_summary]
        elif (
            len(" ".join(raw_summary.split())) > JIRA_SUMMARY_MAX_LEN
            and raw_summary not in raw_desc
        ):
            lines = [raw_summary, "", raw_desc]
        else:
            lines = [raw_desc]
        criteria = [c.strip() for c in story.acceptance_criteria if c.strip()]
        if criteria:
            lines.extend(["", "h3. Acceptance criteria", ""])
            lines.extend(f"* {criterion}" for criterion in criteria)
        lines.extend(["", f"*Risk:* {story.risk_level.value}"])
        return "\n".join(lines)

    @staticmethod
    def _incident_summary(incident: IncidentReport) -> str:
        service = incident.service_name.strip()
        suffix = f" - {service}" if service else ""
        return f"[Incident] {incident.alert_name.strip()}{suffix}"

    @staticmethod
    def _incident_description(incident: IncidentReport) -> str:
        lines = [
            f"*Severity:* {incident.severity.value}",
            f"*Service:* {incident.service_name.strip() or 'unknown'}",
        ]
        if incident.metric_log_evidence.strip():
            lines.extend(["", "h3. Evidence", "", incident.metric_log_evidence.strip()])
        if incident.suggested_remediation.strip():
            lines.extend(
                ["", "h3. Suggested remediation", "", incident.suggested_remediation.strip()]
            )
        return "\n".join(lines)
