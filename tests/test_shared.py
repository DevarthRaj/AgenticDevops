"""Tests for Module 1: shared config, contracts, interfaces and LLM gateway.

No network access and no live OpenRouter calls: the OpenAI SDK is replaced by
an in-memory fake that records every payload it receives.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from shared.config import (
    DEFAULT_FAST_MODEL,
    DEFAULT_JIRA_PROJECT_KEY,
    DEFAULT_PLAN_MODEL,
    DEFAULT_SQLITE_DB_PATH,
    Settings,
    get_settings,
)
from shared.interfaces import CicdAgentProtocol, CodeAgentProtocol, PlanAgentProtocol
from shared.llm_client import (
    DEFAULT_JSON_SYSTEM_PROMPT,
    OpenRouterClient,
    StructuredOutputError,
    extract_json_object,
    strip_markdown_fences,
)
from shared.schemas import (
    TERMINAL_STATUSES,
    AgentOpsState,
    DeploymentArtifact,
    GateDecision,
    GateType,
    IncidentReport,
    PlanArtifact,
    PullRequestArtifact,
    RiskLevel,
    UserStory,
    WorkflowStatus,
    initial_state,
)

ENV_VAR_NAMES = [
    "OPENROUTER_API_KEY",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_PLAN_MODEL",
    "OPENROUTER_FAST_MODEL",
    "OPENROUTER_MODEL",
    "JIRA_URL",
    "JIRA_EMAIL",
    "JIRA_API_TOKEN",
    "JIRA_PROJECT_KEY",
    "SQLITE_DB_PATH",
    "AGENTOPS_MODE",
    "AGENTOPS_LIVE_PLANNING",
]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the developer's real ``.env`` / shell."""
    for name in ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()


# --------------------------------------------------------------------------- config


def test_settings_defaults() -> None:
    config = Settings(_env_file=None)

    assert config.openrouter_api_key == "dummy-key"
    assert config.openrouter_plan_model == DEFAULT_PLAN_MODEL
    assert config.openrouter_fast_model == DEFAULT_FAST_MODEL
    assert config.jira_project_key == DEFAULT_JIRA_PROJECT_KEY
    assert config.sqlite_db_path == DEFAULT_SQLITE_DB_PATH
    assert config.agentops_mode == "standalone"
    assert config.is_standalone is True
    assert config.jira_configured is False


def test_settings_read_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("OPENROUTER_PLAN_MODEL", "qwen/qwen3-coder:free")
    monkeypatch.setenv("SQLITE_DB_PATH", "./custom/state.db")
    monkeypatch.setenv("AGENTOPS_MODE", "integrated")
    monkeypatch.setenv("JIRA_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "dev@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "token")

    config = Settings(_env_file=None)

    assert config.openrouter_api_key == "sk-or-test"
    assert config.openrouter_plan_model == "qwen/qwen3-coder:free"
    assert config.sqlite_db_path == "./custom/state.db"
    assert config.agentops_mode == "integrated"
    assert config.is_standalone is False
    assert config.jira_configured is True


def test_settings_reject_unknown_mode() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, agentops_mode="hybrid")


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


# -------------------------------------------------------------------------- schemas


def test_enum_members_and_values() -> None:
    assert {member.value for member in RiskLevel} == {"low", "medium", "high"}
    assert GateType.GATE_2_MERGE.value == "gate_2_merge"
    assert {member.value for member in WorkflowStatus} == {
        "planning",
        "clarifying",
        "waiting_gate_1",
        "coding",
        "validating",
        "waiting_gate_2",
        "deploying",
        "waiting_gate_3",
        "completed",
        "rejected",
        "failed",
    }
    assert set(TERMINAL_STATUSES) == {
        WorkflowStatus.COMPLETED,
        WorkflowStatus.REJECTED,
        WorkflowStatus.FAILED,
    }


def test_user_story_defaults_and_validation() -> None:
    story = UserStory(summary="Add /health endpoint")

    assert story.jira_key is None
    assert story.risk_level is RiskLevel.LOW
    assert story.acceptance_criteria == []

    with pytest.raises(ValidationError):
        UserStory()


def test_plan_artifact_defaults_are_independent() -> None:
    first = PlanArtifact(epic_title="Epic A")
    second = PlanArtifact(epic_title="Epic B")

    first.clarifying_questions.append("Which database?")
    first.user_stories.append(UserStory(summary="Story"))

    assert second.clarifying_questions == []
    assert second.user_stories == []
    assert second.is_ambiguous is False
    assert second.risk_level is RiskLevel.LOW
    assert first.needs_clarification is True
    assert second.needs_clarification is False


def test_plan_artifact_parses_nested_payload() -> None:
    plan = PlanArtifact.model_validate(
        {
            "epic_title": "Inventory reservation",
            "risk_level": "medium",
            "user_stories": [
                {
                    "summary": "Reserve stock",
                    "description": "Lock stock for 10 minutes",
                    "acceptance_criteria": ["Reservation expires"],
                    "risk_level": "high",
                }
            ],
            "implementation_steps": ["Add table", "Add endpoint"],
        }
    )

    assert plan.risk_level is RiskLevel.MEDIUM
    assert isinstance(plan.user_stories[0], UserStory)
    assert plan.user_stories[0].risk_level is RiskLevel.HIGH
    assert plan.user_stories[0].description == "Lock stock for 10 minutes"


def test_declared_models_reject_empty_required_fields() -> None:
    with pytest.raises(ValidationError):
        PullRequestArtifact(branch_name="", pr_url="u", diff_summary="d", ci_status="passed")
    with pytest.raises(ValidationError):
        DeploymentArtifact(image_tag="", container_status="running", endpoint_url="http://x")
    with pytest.raises(ValidationError):
        IncidentReport(alert_name="", severity=RiskLevel.HIGH)


def test_pull_request_and_deployment_round_trip() -> None:
    pull_request = PullRequestArtifact(
        branch_name="agentops/AGOPS-12",
        pr_url="https://github.com/org/repo/pull/12",
        diff_summary="Adds /health",
        ci_status="passed",
    )
    deployment = DeploymentArtifact(
        image_tag="app:1.0.0",
        container_status="running",
        endpoint_url="http://localhost:8000",
    )

    assert PullRequestArtifact.model_validate_json(pull_request.model_dump_json()) == pull_request
    assert DeploymentArtifact.model_validate_json(deployment.model_dump_json()) == deployment


def test_incident_report_optional_jira_key() -> None:
    incident = IncidentReport(
        alert_name="HighErrorRate",
        severity="high",
        service_name="inventory-api",
        metric_log_evidence="rate(http_5xx[5m]) = 0.42",
        suggested_remediation="Roll back image tag",
    )

    assert incident.severity is RiskLevel.HIGH
    assert incident.jira_incident_key is None


def test_gate_decision_defaults_and_rejection() -> None:
    approved = GateDecision(
        thread_id="thread-1",
        gate=GateType.GATE_1_PLAN,
        approved=True,
    )
    rejected = GateDecision(
        thread_id="thread-1",
        gate="gate_1_plan",
        approved=False,
        review_comments="Split the epic",
    )

    assert approved.review_comments == ""
    assert approved.is_rejection is False
    assert rejected.gate is GateType.GATE_1_PLAN
    assert rejected.is_rejection is True

    with pytest.raises(ValidationError):
        GateDecision(thread_id="thread-1", gate=GateType.GATE_1_PLAN)


def test_unknown_fields_are_ignored_for_llm_resilience() -> None:
    plan = PlanArtifact(epic_title="Epic", model_confidence=0.9)

    assert plan.epic_title == "Epic"
    dumped = plan.model_dump()
    assert "model_confidence" not in dumped


def test_state_annotations_cover_every_contract() -> None:
    assert set(AgentOpsState.__annotations__) == {
        "thread_id",
        "requirement",
        "source_type",
        "clarifications",
        "plan",
        "pull_request",
        "pr_artifact",
        "deployment",
        "incident",
        "repo_url",
        "dry_run",
        "current_gate",
        "status",
        "review_comments",
        "retry_count",
        "error",
    }


def test_initial_state() -> None:
    state = initial_state("thread-42", "Add audit logging", source_type="incident")

    assert state["thread_id"] == "thread-42"
    assert state["requirement"] == "Add audit logging"
    assert state["source_type"] == "incident"
    assert state["status"] is WorkflowStatus.PLANNING
    assert state["current_gate"] is None
    assert state["plan"] is None
    assert state["retry_count"] == 0
    assert state["error"] is None
    assert state["clarifications"] == ""


# ------------------------------------------------------------------------ interfaces


class _DummyPlanAgent:
    def generate_plan(
        self,
        requirement: str,
        source_type: str = "feature",
        clarifications: str = "",
        review_comments: str = "",
    ) -> PlanArtifact:
        return PlanArtifact(epic_title=requirement)


class _DummyCodeAgent:
    def run_coding(self, state: AgentOpsState) -> PullRequestArtifact:
        return PullRequestArtifact(
            branch_name="agentops/test",
            pr_url="https://example.test/pr/1",
            diff_summary="change",
            ci_status="passed",
        )


class _DummyCicdAgent:
    def run_validation(self, state: AgentOpsState) -> PullRequestArtifact:
        return PullRequestArtifact(
            branch_name="agentops/test",
            pr_url="https://example.test/pr/1",
            diff_summary="change",
            ci_status="passed",
        )

    def run_deployment(self, state: AgentOpsState) -> DeploymentArtifact:
        return DeploymentArtifact(
            image_tag="app:test",
            container_status="running",
            endpoint_url="http://localhost:9000",
        )


class _IncompleteCicdAgent:
    def run_validation(self, state: AgentOpsState) -> PullRequestArtifact:
        raise NotImplementedError


def test_protocols_accept_structural_implementations() -> None:
    assert isinstance(_DummyPlanAgent(), PlanAgentProtocol)
    assert isinstance(_DummyCodeAgent(), CodeAgentProtocol)
    assert isinstance(_DummyCicdAgent(), CicdAgentProtocol)


def test_protocols_reject_incomplete_implementations() -> None:
    assert not isinstance(_IncompleteCicdAgent(), CicdAgentProtocol)
    assert not isinstance(object(), CodeAgentProtocol)


def test_orchestrator_can_consume_agents_through_protocols_only() -> None:
    def drive_planning(agent: PlanAgentProtocol) -> PlanArtifact:
        return agent.generate_plan("Add metrics endpoint")

    def drive_coding(agent: CodeAgentProtocol, state: AgentOpsState) -> PullRequestArtifact:
        return agent.run_coding(state)

    plan = drive_planning(_DummyPlanAgent())
    pull_request = drive_coding(_DummyCodeAgent(), initial_state("t-1", plan.epic_title))

    assert plan.epic_title == "Add metrics endpoint"
    assert pull_request.ci_status == "passed"


# ----------------------------------------------------------------------- llm parsing


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('Here you go:\n```json\n{"a": {"b": 2}}\n```\nThanks', '{"a": {"b": 2}}'),
        ('```json\n{"a": 1}', '{"a": 1}'),
        ("   ", ""),
    ],
)
def test_strip_markdown_fences(raw: str, expected: str) -> None:
    assert strip_markdown_fences(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('Sure! {"a": 1} hope that helps', '{"a": 1}'),
        ('{"outer": {"inner": 2}}', '{"outer": {"inner": 2}}'),
    ],
)
def test_extract_json_object(raw: str, expected: str) -> None:
    assert extract_json_object(raw) == expected


def test_extract_json_object_without_json_raises() -> None:
    with pytest.raises(ValueError, match="no JSON object"):
        extract_json_object("I cannot help with that")


# ----------------------------------------------------------------------- llm client


class _FakeCompletions:
    def __init__(self, responses: list[str | None]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("fake client ran out of canned responses")
        content = self._responses.pop(0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
        )


class _FakeOpenAI:
    def __init__(self, responses: list[str | None]) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(responses))

    @property
    def calls(self) -> list[dict]:
        return self.chat.completions.calls


def build_client(responses: list[str | None], **kwargs):
    settings = Settings(_env_file=None)
    fake = _FakeOpenAI(responses)
    return OpenRouterClient(settings=settings, client=fake, **kwargs), fake


def test_complete_routes_to_plan_model_with_token_cap() -> None:
    client, fake = build_client(["hello"], max_retries=0)

    answer = client.complete("Summarise this log", max_tokens=77)

    assert answer == "hello"
    call = fake.calls[0]
    assert call["model"] == DEFAULT_PLAN_MODEL
    assert call["max_tokens"] == 77
    assert call["messages"] == [{"role": "user", "content": "Summarise this log"}]
    assert call["timeout"] == client.timeout
    assert client.last_usage == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }


def test_complete_routes_to_fast_model_and_honours_explicit_model() -> None:
    client, fake = build_client(["a", "b"], max_retries=0)
    system = "You triage incidents."

    client.complete("triage", task="fast", system=system)
    client.complete("triage", model="custom/model:free")

    assert fake.calls[0]["model"] == DEFAULT_FAST_MODEL
    assert fake.calls[0]["messages"][0] == {"role": "system", "content": system}
    assert fake.calls[1]["model"] == "custom/model:free"


def test_resolve_model_rejects_unknown_task() -> None:
    client, _ = build_client([])

    with pytest.raises(ValueError, match="unknown task"):
        client.resolve_model(task="turbo")  # type: ignore[arg-type]


def test_structured_parses_plain_json() -> None:
    payload = '{"epic_title": "Audit logging", "risk_level": "medium"}'
    client, fake = build_client([payload], max_retries=0)

    plan = client.structured("Plan audit logging", PlanArtifact, max_tokens=512)

    assert isinstance(plan, PlanArtifact)
    assert plan.risk_level is RiskLevel.MEDIUM
    assert fake.calls[0]["max_tokens"] == 512
    prompt = fake.calls[0]["messages"][-1]["content"]
    assert "JSON Schema" in prompt
    assert "epic_title" in prompt
    assert fake.calls[0]["messages"][0] == {
        "role": "system",
        "content": DEFAULT_JSON_SYSTEM_PROMPT,
    }


def test_structured_parses_fenced_json_with_preamble() -> None:
    reply = 'Sure, here is the plan:\n```json\n{"epic_title": "Health check"}\n```'
    client, _ = build_client([reply], max_retries=0)

    plan = client.structured("Plan health check", PlanArtifact)

    assert isinstance(plan, PlanArtifact)
    assert plan.epic_title == "Health check"


def test_structured_retries_with_repair_feedback() -> None:
    valid = '{"alert_name": "HighLatency", "severity": "high"}'
    client, fake = build_client(["not json at all", valid], max_retries=1)

    incident = client.structured("Classify this incident", IncidentReport)

    assert isinstance(incident, IncidentReport)
    assert incident.severity is RiskLevel.HIGH
    assert len(fake.calls) == 2
    repair_messages = fake.calls[1]["messages"]
    assert repair_messages[-2]["role"] == "assistant"
    assert repair_messages[-2]["content"] == "not json at all"
    assert repair_messages[-1]["role"] == "user"
    assert "not valid JSON" in repair_messages[-1]["content"]


def test_structured_retries_when_schema_validation_fails() -> None:
    bad_schema = '{"alert_name": "HighLatency"}'
    good_schema = '{"alert_name": "HighLatency", "severity": "low"}'
    client, fake = build_client([bad_schema, good_schema], max_retries=1)

    incident = client.structured("Classify", IncidentReport)

    assert incident.severity is RiskLevel.LOW
    assert len(fake.calls) == 2


def test_structured_raises_after_exhausting_retries() -> None:
    client, fake = build_client(["nope", "still nope", "definitely not json"], max_retries=2)

    with pytest.raises(StructuredOutputError, match="IncidentReport"):
        client.structured("Classify", IncidentReport)

    assert len(fake.calls) == 3


def test_structured_rejects_empty_prompt() -> None:
    client, _ = build_client([], max_retries=0)

    with pytest.raises(ValueError, match="prompt must not be empty"):
        client.structured("   ", PlanArtifact)


def test_client_is_lazy_until_first_call() -> None:
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-unit-test")

    client = OpenRouterClient(settings=settings)

    assert client._client is None
    assert client.plan_model == DEFAULT_PLAN_MODEL
    assert client.fast_model == DEFAULT_FAST_MODEL
    client.close()  # must be a no-op when the client was never built


def test_structured_retries_empty_completion() -> None:
    client, fake = build_client([None, '{"epic_title": "Readiness"}'], max_retries=1)

    assert client.structured("Plan a readiness check", PlanArtifact).epic_title == "Readiness"
    assert len(fake.calls) == 2


def test_chat_retries_transient_openai_errors_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    import openai

    sleeps: list[float] = []
    monkeypatch.setattr("shared.llm_client.time.sleep", sleeps.append)
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    errors = [
        openai.InternalServerError(
            "502 Bad Gateway",
            response=httpx.Response(502, request=request),
            body=None,
        ),
        openai.APIConnectionError(request=request),
        openai.RateLimitError(
            "429 Too Many Requests",
            response=httpx.Response(429, request=request),
            body=None,
        ),
    ]
    success = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="recovered"))],
        usage=None,
    )
    attempts = 0

    def fake_create(**kwargs):
        nonlocal attempts
        if attempts < len(errors):
            err = errors[attempts]
            attempts += 1
            raise err
        attempts += 1
        return success

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    client = OpenRouterClient(settings=Settings(_env_file=None), client=fake, max_retries=0)

    assert client.complete("hello") == "recovered"
    assert attempts == 4
    assert sleeps == [2.0, 4.0, 8.0]


def test_chat_raises_after_exhausting_transient_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    import openai

    sleeps: list[float] = []
    monkeypatch.setattr("shared.llm_client.time.sleep", sleeps.append)
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")

    def always_fail(**kwargs):
        raise openai.RateLimitError(
            "429 Too Many Requests",
            response=httpx.Response(429, request=request),
            body=None,
        )

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=always_fail)))
    client = OpenRouterClient(settings=Settings(_env_file=None), client=fake, max_retries=0)

    with pytest.raises(openai.RateLimitError):
        client.complete("hello")
    assert sleeps == [2.0, 4.0, 8.0]


@pytest.mark.parametrize(
    ("base_url", "expected_tokens", "expect_think_false"),
    [
        ("https://generativelanguage.googleapis.com/v1beta/openai/", 32768, False),
        ("https://openrouter.ai/api/v1", 32768, False),
        ("http://localhost:11434/v1", 8192, True),
        ("http://127.0.0.1:11434/v1", 8192, True),
    ],
)
def test_chat_selects_max_tokens_and_ollama_extra_body(
    base_url: str, expected_tokens: int, expect_think_false: bool
) -> None:
    cfg = Settings(_env_file=None, openrouter_base_url=base_url)
    fake = _FakeOpenAI(["ok"])
    client = OpenRouterClient(settings=cfg, client=fake, max_retries=0)

    assert client.complete("hello") == "ok"
    call = fake.calls[0]
    assert call["max_tokens"] == expected_tokens
    if expect_think_false:
        assert call["extra_body"] == {"think": False}
    else:
        assert call.get("extra_body", {}).get("think") is None


def test_structured_logs_finish_reason_on_parse_failure(caplog: pytest.LogCaptureFixture) -> None:
    truncated = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content='{"epic_title": "Cut off'),
                finish_reason="length",
            )
        ],
        usage=None,
    )
    fake = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: truncated))
    )
    client = OpenRouterClient(settings=Settings(_env_file=None), client=fake, max_retries=0)

    with caplog.at_level("WARNING", logger="shared.llm_client"), pytest.raises(
        StructuredOutputError
    ):
        client.structured("Plan it", PlanArtifact)

    assert "finish_reason='length'" in caplog.text
