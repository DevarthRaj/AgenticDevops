"""Offline unit tests for the Track B Code Agent."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from agents.code_agent import CodeAgent, code_node
from agents.code_agent.coder import (
    CI_WORKFLOW_PATH,
    SUPPORTED_LANGUAGES,
    GeneratedCodePlan,
    _build_ci_workflow,
    _detect_language,
)
from integrations.github_client import GitHubAdapter
from shared.config import Settings, get_settings
from shared.interfaces import CodeAgentProtocol
from shared.schemas import PlanArtifact, PullRequestArtifact, RiskLevel, UserStory


class RecordingGitHub(GitHubAdapter):
    """Offline GitHubAdapter subclass that records every call and payload."""

    def __init__(self, repo_files: dict[str, str] | None = None) -> None:
        super().__init__(settings=Settings(_env_file=None), dry_run=True)
        self.repo_files = repo_files if repo_files is not None else {}
        self.calls: list[str] = []
        self.committed_files: dict[str, str] = {}
        self.last_repo_url: str = ""
        self.last_branch: str = ""
        self.last_message: str = ""
        self.last_pr_title: str = ""
        self.last_pr_body: str = ""

    def read_repo_files(
        self, repo_url: str = "", branch: str = "main", max_files: int = 30
    ) -> dict[str, str]:
        self.calls.append("read_repo_files")
        self.last_repo_url = repo_url
        return dict(list(self.repo_files.items())[:max_files])

    def create_branch(
        self, branch_name: str, repo_url: str = "", base_branch: str = "main"
    ) -> str:
        self.calls.append("create_branch")
        self.last_branch = branch_name
        return super().create_branch(branch_name, repo_url=repo_url, base_branch=base_branch)

    def commit_files(
        self, branch_name: str, files: dict[str, str], message: str, repo_url: str = ""
    ) -> str:
        self.calls.append("commit_files")
        self.committed_files = dict(files)
        self.last_message = message
        return super().commit_files(branch_name, files, message, repo_url=repo_url)

    def open_pull_request(
        self,
        branch_name: str,
        title: str,
        body: str,
        repo_url: str = "",
        base_branch: str = "main",
    ) -> str:
        self.calls.append("open_pull_request")
        self.last_pr_title = title
        self.last_pr_body = body
        return super().open_pull_request(
            branch_name, title, body, repo_url=repo_url, base_branch=base_branch
        )


def _sample_plan() -> PlanArtifact:
    return PlanArtifact(
        epic_title="Add health endpoint",
        jira_issue_key="AGOPS-101",
        implementation_steps=[
            "Expose GET /health returning HTTP 200",
            "Add unit test for /health",
        ],
        user_stories=[
            UserStory(
                summary="Health check route",
                description="Return JSON ok payload",
                acceptance_criteria=["GET /health returns 200"],
                risk_level=RiskLevel.LOW,
                jira_key="AGOPS-102",
            )
        ],
        risk_level=RiskLevel.LOW,
    )


# ----------------------------------------------------------- _detect_language


@pytest.mark.parametrize(
    ("files", "plan_text", "expected"),
    [
        # Existing repository files
        ({"requirements.txt": "fastapi\n", "app/main.py": ""}, "", "python"),
        ({"pyproject.toml": "", "src/service.py": ""}, "", "python"),
        ({"package.json": "{}", "src/index.js": ""}, "", "node"),
        ({"package.json": "{}", "package-lock.json": "{}", "src/index.js": ""}, "", "node"),
        ({"tsconfig.json": "{}", "src/app.ts": ""}, "", "typescript"),
        (
            {"package.json": "{}", "package-lock.json": "{}", "tsconfig.json": "{}", "a.ts": ""},
            "",
            "typescript",
        ),
        ({"pom.xml": "", "src/Main.java": ""}, "", "java"),
        ({"build.gradle": "", "App.java": ""}, "", "java"),
        ({"build.gradle.kts": "", "src/Main.kt": ""}, "", "kotlin"),
        ({"Makefile": "", "src/main.c": "", "src/util.h": ""}, "", "c"),
        ({"CMakeLists.txt": "", "lib.c": ""}, "", "c"),
        ({"CMakeLists.txt": "", "src/main.cpp": ""}, "", "cpp"),
        ({"Makefile": "", "src/engine.cpp": "", "src/engine.h": ""}, "", "cpp"),
        ({"MyApp.csproj": "", "Program.cs": ""}, "", "csharp"),
        ({"MyApp.sln": ""}, "", "csharp"),
        ({"go.mod": "", "main.go": ""}, "", "go"),
        ({"Cargo.toml": "", "src/lib.rs": ""}, "", "rust"),
        ({"Gemfile": "", "lib/app.rb": ""}, "", "ruby"),
        ({"composer.json": "", "src/index.php": ""}, "", "php"),
        ({"Package.swift": "", "Sources/App.swift": ""}, "", "swift"),
        ({"App.xcodeproj/project.pbxproj": ""}, "", "swift"),
        ({"pubspec.yaml": "", "lib/main.dart": ""}, "", "dart"),
        # Explicit language mentions in plan text
        ({}, "Build a JavaScript Express API with npm", "node"),
        ({}, "Build a TypeScript NestJS API", "typescript"),
        ({}, "Implement a Spring Boot service using Maven", "java"),
        ({}, "Create a Kotlin Ktor microservice", "kotlin"),
        ({}, "Write a C program compiled with gcc", "c"),
        ({}, "Write a C++ service using g++", "cpp"),
        ({}, "Build a C# service with dotnet", "csharp"),
        ({}, "Write a REST API in Go", "go"),
        ({}, "Build a CLI using Rust and cargo", "rust"),
        ({}, "Create a Ruby on Rails API", "ruby"),
        ({}, "Create a Laravel PHP backend", "php"),
        ({}, "Build a SwiftUI module", "swift"),
        ({}, "Write a Dart CLI package", "dart"),
        ({}, "Add a FastAPI route tested with pytest", "python"),
        # Domain-based inference when no files or explicit language are given
        ({}, "Build an Android attendance tracker", "java"),
        ({}, "Build a Kotlin Android app", "kotlin"),
        ({}, "Create an iOS habit tracker", "swift"),
        ({}, "Build a Flutter budget app", "dart"),
        ({}, "Build a Unity inventory system", "csharp"),
        ({}, "Create an ASP.NET billing API", "csharp"),
        ({}, "Write embedded firmware for a temperature sensor", "c"),
        ({}, "Build a machine learning fraud detector", "python"),
        ({}, "Build an AI neural network classifier", "python"),
        ({}, "Create a cloud CLI tool for Kubernetes", "go"),
        ({}, "Build a web app for team scheduling", "typescript"),
        # Safe fallbacks & precedence
        ({}, "Add Track C observability note", "python"),
        ({}, "Update documentation", "python"),
        ({"package.json": "{}"}, "Add a Python script", "node"),
    ],
)
def test_detect_language(files: dict[str, str], plan_text: str, expected: str) -> None:
    assert _detect_language(files, plan_text) == expected


# ---------------------------------------------------------- _build_ci_workflow


@pytest.mark.parametrize(
    ("language", "expected_command"),
    [
        ("python", "pytest"),
        ("Python", "pytest"),
        ("node", "npm test"),
        ("typescript", "tsc --noEmit"),
        ("java", "mvn test"),
        ("kotlin", "gradlew test"),
        ("c", "gcc"),
        ("cpp", "g++"),
        ("csharp", "dotnet test"),
        ("go", "go test"),
        ("rust", "cargo test"),
        ("ruby", "rspec"),
        ("php", "phpunit"),
        ("swift", "swift test"),
        ("dart", "dart test"),
    ],
)
def test_build_ci_workflow_returns_valid_yaml(language: str, expected_command: str) -> None:
    workflow = _build_ci_workflow(language)
    parsed = yaml.safe_load(workflow)

    assert isinstance(parsed, dict)
    assert "name" in parsed
    assert "jobs" in parsed
    assert expected_command in workflow


def test_all_supported_languages_have_ci_templates() -> None:
    for lang in SUPPORTED_LANGUAGES:
        parsed = yaml.safe_load(_build_ci_workflow(lang))
        assert isinstance(parsed, dict)
        assert "jobs" in parsed


def test_build_ci_workflow_rejects_unknown_language() -> None:
    with pytest.raises(ValueError, match="Unsupported language"):
        _build_ci_workflow("cobol")


# ----------------------------------------------------------- GeneratedCodePlan


def test_generated_code_plan_preserves_file_contents_and_ci_yaml() -> None:
    plan = GeneratedCodePlan(
        branch_name="feat/demo",
        commit_message="feat: demo",
        pr_title="Demo PR",
        pr_body="Body",
        files={"app.py": "def run():\n    return 1\n"},
        ci_workflow_yaml="name: Custom\n",
    )

    assert plan.files["app.py"] == "def run():\n    return 1\n"
    assert plan.ci_workflow_yaml == "name: Custom\n"


# ------------------------------------------------------------------ CodeAgent


def test_code_agent_satisfies_protocol() -> None:
    agent = CodeAgent(dry_run=True)

    assert isinstance(agent, CodeAgentProtocol)


def test_code_agent_run_dry_run_with_plan_artifact() -> None:
    github = RecordingGitHub(repo_files={"requirements.txt": "fastapi\n", "app/main.py": ""})
    agent = CodeAgent(github=github, dry_run=True)
    state: dict[str, Any] = {
        "repo_url": "https://github.com/acme/sample-app.git",
        "plan": _sample_plan(),
    }

    artifact = agent.run(state)

    assert isinstance(artifact, PullRequestArtifact)
    assert github.calls == [
        "read_repo_files",
        "create_branch",
        "commit_files",
        "open_pull_request",
    ]
    assert github.last_repo_url == "https://github.com/acme/sample-app.git"
    assert artifact.branch_name == "feat/agops-101-add-health-endpoint"
    assert artifact.pr_url == "https://github.com/acme/sample-app/pull/101"
    assert artifact.ci_status == "pending"
    assert CI_WORKFLOW_PATH in github.committed_files
    assert "pytest" in github.committed_files[CI_WORKFLOW_PATH]
    assert "AGOPS-101" in github.last_pr_title
    assert "Expose GET /health" in github.last_pr_body
    assert artifact.diff_summary

    assert agent.run(state) == artifact


@pytest.mark.parametrize(
    ("repo_files", "expected_command"),
    [
        ({"package.json": "{}"}, "npm test"),
        ({"pom.xml": ""}, "mvn test"),
        ({"Makefile": "", "main.c": ""}, "gcc"),
        ({"Cargo.toml": ""}, "cargo test"),
        ({"go.mod": ""}, "go test"),
    ],
)
def test_code_agent_run_adds_language_specific_ci_workflow(
    repo_files: dict[str, str], expected_command: str
) -> None:
    github = RecordingGitHub(repo_files=repo_files)
    agent = CodeAgent(github=github, dry_run=True)

    artifact = agent.run({"plan": _sample_plan().model_dump(), "repo_url": "acme/demo"})

    assert artifact.ci_status == "pending"
    assert CI_WORKFLOW_PATH in github.committed_files
    assert expected_command in github.committed_files[CI_WORKFLOW_PATH]


def test_code_agent_run_handles_missing_plan_using_domain_inference() -> None:
    github = RecordingGitHub()
    agent = CodeAgent(github=github, dry_run=True)

    artifact = agent.run({"requirement": "Build a Flutter habit tracker"})

    assert artifact.branch_name.startswith("feat/")
    assert artifact.ci_status == "pending"
    assert "dart test" in github.committed_files[CI_WORKFLOW_PATH]
    assert any(path.endswith(".dart") for path in github.committed_files)


@pytest.mark.parametrize(
    ("language", "file_path", "file_body", "custom_ci"),
    [
        (
            "rust",
            "src/main.rs",
            'fn main() { println!("ok"); }\n',
            "name: Rust CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: cargo test --all-features\n",
        ),
        (
            "go",
            "cmd/api/main.go",
            "package main\nfunc main() {}\n",
            "name: Go CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: go test -race ./...\n",
        ),
        (
            "elixir",
            "lib/app.ex",
            "defmodule App do\nend\n",
            "name: Elixir CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: mix test\n",
        ),
    ],
)
def test_code_agent_live_mode_honors_llm_ci_workflow_yaml(
    language: str, file_path: str, file_body: str, custom_ci: str
) -> None:
    github = RecordingGitHub(repo_files={})
    llm = Mock()
    llm.structured.return_value = GeneratedCodePlan(
        branch_name=f"feat/{language}-service",
        commit_message=f"feat: scaffold {language} service",
        pr_title=f"Add {language} service",
        pr_body="Generated from domain inference.",
        files={file_path: file_body},
        ci_workflow_yaml=custom_ci,
    )
    agent = CodeAgent(github=github, dry_run=False, llm=llm)

    artifact = agent.run({"requirement": "Build a high-throughput cloud API"})

    prompt = llm.structured.call_args.args[0]
    assert "infer the best-fit language(s) from the application domain" in prompt
    assert "ci_workflow_yaml" in prompt
    assert artifact.ci_status == "pending"
    assert github.committed_files[CI_WORKFLOW_PATH] == custom_ci
    assert github.committed_files[file_path] == file_body


def test_code_agent_prefers_explicit_files_ci_over_ci_workflow_yaml() -> None:
    github = RecordingGitHub(repo_files={})
    explicit_ci = "name: Explicit CI\non: [push]\njobs: {}\n"
    llm = Mock()
    llm.structured.return_value = GeneratedCodePlan(
        branch_name="feat/rust-explicit-ci",
        commit_message="feat: add rust app",
        pr_title="Rust app",
        pr_body="Uses explicit workflow file.",
        files={"src/lib.rs": "pub fn ok() -> bool { true }\n", CI_WORKFLOW_PATH: explicit_ci},
        ci_workflow_yaml="name: Should Not Be Used\n",
    )
    agent = CodeAgent(github=github, dry_run=False, llm=llm)

    agent.run({"requirement": "Build a Rust library"})

    assert github.committed_files[CI_WORKFLOW_PATH] == explicit_ci


def test_code_agent_dry_run_never_builds_llm_client() -> None:
    agent = CodeAgent(dry_run=True)

    assert agent._llm is None
    with pytest.raises(RuntimeError, match="dry_run"):
        _ = agent.llm


# ------------------------------------------------------------------- code_node


def test_code_node_defaults_to_dry_run_when_api_key_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "dummy-key")
    get_settings.cache_clear()
    try:
        result = code_node(
            {
                "repo_url": "https://github.com/acme/demo",
                "plan": _sample_plan().model_dump(),
            }
        )
    finally:
        get_settings.cache_clear()

    assert set(result.keys()) == {"pr_artifact"}
    artifact = PullRequestArtifact.model_validate(result["pr_artifact"])
    assert artifact.ci_status == "pending"
    assert artifact.pr_url == "https://github.com/acme/demo/pull/101"


def test_code_node_honours_state_dry_run_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-real-looking-test-key")
    get_settings.cache_clear()
    try:
        result = code_node(
            {
                "dry_run": True,
                "repo_url": "acme/demo",
                "plan": _sample_plan(),
            }
        )
    finally:
        get_settings.cache_clear()

    artifact = PullRequestArtifact.model_validate(result["pr_artifact"])
    assert artifact.branch_name == "feat/agops-101-add-health-endpoint"
    assert artifact.ci_status == "pending"


def test_code_agent_falls_back_to_two_stage_generation_on_truncation() -> None:
    from agents.code_agent.coder import CodeManifest, FileManifestEntry
    from shared.llm_client import StructuredOutputError

    github = RecordingGitHub(repo_files={})
    llm = Mock()
    llm.structured.side_effect = [
        StructuredOutputError("truncated JSON"),
        CodeManifest(
            branch_name="feat/static-site",
            commit_message="feat: add landing page",
            pr_title="Add landing page",
            pr_body="Two-stage generation.",
            files=[
                FileManifestEntry(path="index.html", purpose="Main page"),
                FileManifestEntry(path="styles.css", purpose="Page styling"),
                FileManifestEntry(path="app.js", purpose="Interactivity"),
            ],
        ),
    ]
    llm.complete.side_effect = [
        "```html\n<!doctype html><html><body>Hi</body></html>\n```",
        "```css\nbody { color: #111; }\n```",
        "```javascript\nconsole.log('ready');\n```",
    ]
    agent = CodeAgent(github=github, dry_run=False, llm=llm)

    artifact = agent.run({"requirement": "Build a static landing page"})

    assert artifact.ci_status == "pending"
    assert llm.structured.call_count == 2
    assert llm.complete.call_count == 3
    assert github.committed_files["index.html"].startswith("<!doctype html>")
    assert "body { color: #111; }" in github.committed_files["styles.css"]
    assert "console.log('ready');" in github.committed_files["app.js"]
    ci_yaml = github.committed_files[CI_WORKFLOW_PATH]
    assert isinstance(yaml.safe_load(ci_yaml), dict)
    assert "npm install" not in ci_yaml
    assert "npm test" not in ci_yaml
    assert "node --check" in ci_yaml


def test_code_agent_overrides_npm_ci_for_static_html_site() -> None:
    github = RecordingGitHub(repo_files={})
    llm = Mock()
    llm.structured.return_value = GeneratedCodePlan(
        branch_name="feat/static-override",
        commit_message="feat: add static app",
        pr_title="Add static app",
        pr_body="Static HTML/CSS/JS.",
        files={
            "index.html": "<!doctype html><html><body>Hello</body></html>\n",
            "app.js": "console.log('ok');\n",
        },
        ci_workflow_yaml=(
            "name: Bad\non: [push]\njobs:\n  t:\n    steps:\n      - run: npm install\n"
        ),
    )
    agent = CodeAgent(github=github, dry_run=False, llm=llm)

    agent.run({"requirement": "Build a portfolio site"})

    ci_yaml = github.committed_files[CI_WORKFLOW_PATH]
    assert "npm install" not in ci_yaml
    assert "npm test" not in ci_yaml
    assert "node --check" in ci_yaml
    assert "HTMLParser" in ci_yaml
