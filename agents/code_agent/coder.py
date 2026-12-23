"""Code generation and pull request agent for Track B.

Reads the approved :class:`~shared.schemas.PlanArtifact` (and optional review
feedback) from graph state, inspects repository context via
:class:`~integrations.github_client.GitHubAdapter`, generates file changes
(deterministically offline in ``dry_run`` mode, or via
:class:`~shared.llm_client.OpenRouterClient` in live mode), ensures a valid
CI workflow exists at ``.github/workflows/ci.yml`` for any target language (or
multi-language repo), and opens a pull request.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from integrations.github_client import GitHubAdapter
from shared.config import DEFAULT_OPENROUTER_API_KEY, Settings, get_settings
from shared.llm_client import OpenRouterClient, StructuredOutputError, strip_markdown_fences
from shared.schemas import AgentOpsState, PlanArtifact, PullRequestArtifact

__all__ = [
    "CI_WORKFLOW_PATH",
    "SUPPORTED_LANGUAGES",
    "CodeAgent",
    "GeneratedCodePlan",
    "_build_ci_workflow",
    "_detect_language",
    "code_node",
]

CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
SUPPORTED_LANGUAGES: tuple[str, ...] = (
    "python",
    "node",
    "typescript",
    "java",
    "kotlin",
    "c",
    "cpp",
    "csharp",
    "go",
    "rust",
    "ruby",
    "php",
    "swift",
    "dart",
)
_MAX_PROMPT_FILE_CHARS = 2000
_MAX_TOTAL_CONTEXT_CHARS = 16000
_SLUG_RE = re.compile(r"[^a-z0-9]+")

_MANIFEST_WEIGHTS: dict[str, dict[str, int]] = {
    "python": {
        "pyproject.toml": 5,
        "requirements.txt": 5,
        "setup.py": 5,
        "setup.cfg": 5,
        "pipfile": 5,
        "poetry.lock": 3,
        "pytest.ini": 5,
        "tox.ini": 5,
    },
    "node": {
        "package.json": 5,
        "package-lock.json": 1,
        "yarn.lock": 1,
        "pnpm-lock.yaml": 1,
    },
    "typescript": {
        "tsconfig.json": 6,
    },
    "java": {
        "pom.xml": 5,
        "build.gradle": 5,
        "gradlew": 5,
        "mvnw": 5,
    },
    "kotlin": {
        "build.gradle.kts": 5,
    },
    "c": {
        "cmakelists.txt": 2,
        "makefile": 1,
        "meson.build": 4,
        "configure.ac": 4,
    },
    "cpp": {
        "cmakelists.txt": 2,
        "makefile": 1,
    },
    "csharp": {
        "global.json": 4,
        "nuget.config": 4,
    },
    "go": {
        "go.mod": 5,
        "go.sum": 3,
        "go.work": 4,
    },
    "rust": {
        "cargo.toml": 5,
        "cargo.lock": 3,
    },
    "ruby": {
        "gemfile": 5,
        "gemfile.lock": 3,
        "rakefile": 4,
    },
    "php": {
        "composer.json": 5,
        "composer.lock": 3,
    },
    "swift": {
        "package.swift": 5,
    },
    "dart": {
        "pubspec.yaml": 5,
        "pubspec.lock": 3,
    },
}

_PROJECT_SUFFIX_WEIGHTS: dict[str, dict[str, int]] = {
    "csharp": {".csproj": 5, ".sln": 5, ".fsproj": 5},
    "ruby": {".gemspec": 5},
    "swift": {".xcodeproj": 5, ".xcworkspace": 5},
}

_EXTENSION_WEIGHTS: dict[str, dict[str, int]] = {
    "python": {".py": 2, ".pyi": 1},
    "node": {".js": 2, ".jsx": 2, ".mjs": 2, ".cjs": 2},
    "typescript": {".ts": 2, ".tsx": 2},
    "java": {".java": 2},
    "kotlin": {".kt": 2, ".kts": 2},
    "c": {".c": 2, ".h": 1},
    "cpp": {".cpp": 2, ".cc": 2, ".cxx": 2, ".hpp": 1, ".hh": 1, ".hxx": 1},
    "csharp": {".cs": 2},
    "go": {".go": 2},
    "rust": {".rs": 2},
    "ruby": {".rb": 2},
    "php": {".php": 2},
    "swift": {".swift": 2},
    "dart": {".dart": 2},
}

_PLAN_LANGUAGE_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(
        r"\b(python|pytest|fastapi|flask|django|pydantic|pip|uvicorn|pytorch|tensorflow|"
        r"scikit-learn|pandas|numpy)\b",
        re.IGNORECASE,
    ),
    "node": re.compile(
        r"\b(node(?:\.js)?|nodejs|npm|javascript|express|react|jest|vitest|mjs|cjs)\b",
        re.IGNORECASE,
    ),
    "typescript": re.compile(
        r"\b(typescript|tsc|ts-node|nest\.?js|angular|next\.?js|tsx)\b",
        re.IGNORECASE,
    ),
    "java": re.compile(
        r"\b(java|maven|mvn|spring(?:\s+boot)?|gradle|junit)\b",
        re.IGNORECASE,
    ),
    "kotlin": re.compile(
        r"\b(kotlin|ktor|jetpack\s+compose|kotlinx)\b",
        re.IGNORECASE,
    ),
    "c": re.compile(
        r"\b(gcc|clang|c89|c99|c11|c17)\b"
        r"|\bc\s+(?:language|program|project|library|service|app|binary)\b"
        r"|\bin\s+c(?![a-z0-9_+#])",
        re.IGNORECASE,
    ),
    "cpp": re.compile(
        r"(?<!\w)c\+\+(?!\w)|(?<!\w)g\+\+(?!\w)|(?<!\w)clang\+\+(?!\w)"
        r"|\b(cpp|cxx|stl|boost|qt|unreal)\b",
        re.IGNORECASE,
    ),
    "csharp": re.compile(
        r"(?<!\w)c#(?!\w)|(?<!\w)\.net\b"
        r"|\b(csharp|c\s+sharp|dotnet|asp\.net|aspnet|blazor|xunit|nunit|nuget)\b",
        re.IGNORECASE,
    ),
    "go": re.compile(
        r"\b(golang|gin|fiber|cobra)\b"
        r"|\bgo\s+(?:language|module|service|api|cli|server|app|binary|backend|tool|"
        r"microservice|webhook|project|code|program)\b"
        r"|\b(?:in|using|with)\s+go\b",
        re.IGNORECASE,
    ),
    "rust": re.compile(
        r"\b(rust|rustlang|cargo|tokio|axum|actix|serde|clippy)\b",
        re.IGNORECASE,
    ),
    "ruby": re.compile(
        r"\b(ruby|rails|rspec|bundler|sinatra|gemfile|rake)\b",
        re.IGNORECASE,
    ),
    "php": re.compile(
        r"\b(php|laravel|symfony|composer|phpunit|wordpress)\b",
        re.IGNORECASE,
    ),
    "swift": re.compile(
        r"\b(swift|swiftui|xcode|uikit|cocoa|xctest|spm)\b",
        re.IGNORECASE,
    ),
    "dart": re.compile(
        r"\b(dart|pubspec|riverpod|bloc)\b",
        re.IGNORECASE,
    ),
}

_DOMAIN_LANGUAGE_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(
        r"\b(machine\s+learning|deep\s+learning|neural(?:\s+network)?|ai|ml|llm|nlp|"
        r"computer\s+vision|data\s+science|analytics|rag|chatbot|"
        r"reinforcement\s+learning)\b",
        re.IGNORECASE,
    ),
    "typescript": re.compile(
        r"\b(web\s+app|webapp|frontend|dashboard|spa|single\s+page|saas|portal)\b",
        re.IGNORECASE,
    ),
    "java": re.compile(
        r"\b(android|apk)\b",
        re.IGNORECASE,
    ),
    "c": re.compile(
        r"\b(embedded|firmware|microcontroller|bare-metal|kernel|device\s+driver|"
        r"rtos|iot\s+device|arduino|stm32|esp32)\b",
        re.IGNORECASE,
    ),
    "cpp": re.compile(
        r"\b(opengl|vulkan|robotics|ros|dsp|audio\s+engine|3d\s+engine|game\s+engine)\b",
        re.IGNORECASE,
    ),
    "csharp": re.compile(
        r"\b(unity|asp\.net|windows\s+desktop|wpf|winforms|enterprise)\b",
        re.IGNORECASE,
    ),
    "go": re.compile(
        r"\b(cloud\s+cli|kubernetes|k8s|microservice|operator|proxy|devops\s+cli)\b",
        re.IGNORECASE,
    ),
    "rust": re.compile(
        r"\b(wasm|webassembly|systems\s+cli|high-frequency|low-latency)\b",
        re.IGNORECASE,
    ),
    "swift": re.compile(
        r"\b(ios|iphone|ipad|macos|watchos|tvos|apple)\b",
        re.IGNORECASE,
    ),
    "dart": re.compile(
        r"\b(flutter|cross-platform\s+mobile)\b",
        re.IGNORECASE,
    ),
}

_CI_HEADER = (
    "name: CI\n"
    "\n"
    "on:\n"
    "  push:\n"
    "    branches: [main]\n"
    "  pull_request:\n"
    "    branches: [main]\n"
    "\n"
)

_CI_WORKFLOWS: dict[str, str] = {
    "python": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-python@v5\n"
        "        with:\n"
        '          python-version: "3.11"\n'
        "      - name: Install dependencies\n"
        "        run: |\n"
        "          python -m pip install --upgrade pip\n"
        "          if [ -f requirements.txt ]; then pip install -r requirements.txt; fi\n"
        "          pip install pytest\n"
        "      - name: Run tests\n"
        "        run: pytest\n"
    ),
    "node": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-node@v4\n"
        "        with:\n"
        '          node-version: "20"\n'
        "      - name: Install dependencies\n"
        "        run: |\n"
        "          if [ -f package-lock.json ]; then npm ci; else npm install; fi\n"
        "      - name: Run tests\n"
        "        run: npm test\n"
    ),
    "typescript": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-node@v4\n"
        "        with:\n"
        '          node-version: "20"\n'
        "      - name: Install dependencies\n"
        "        run: |\n"
        "          if [ -f package-lock.json ]; then npm ci; else npm install; fi\n"
        "      - name: Type-check\n"
        "        run: npx tsc --noEmit\n"
        "      - name: Run tests\n"
        "        run: npm test --if-present\n"
    ),
    "java": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-java@v4\n"
        "        with:\n"
        '          distribution: "temurin"\n'
        '          java-version: "17"\n'
        '          cache: "maven"\n'
        "      - name: Run tests\n"
        "        run: mvn test\n"
    ),
    "kotlin": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-java@v4\n"
        "        with:\n"
        '          distribution: "temurin"\n'
        '          java-version: "17"\n'
        '          cache: "gradle"\n'
        "      - name: Run tests\n"
        "        run: |\n"
        "          if [ -f gradlew ]; then ./gradlew test; else gradle test; fi\n"
    ),
    "c": _CI_HEADER
    + (
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - name: Install gcc\n"
        "        run: sudo apt-get update && sudo apt-get install -y gcc make\n"
        "      - name: Build with gcc\n"
        "        run: |\n"
        "          if [ -f Makefile ]; then\n"
        "            make\n"
        "          else\n"
        "            sources=$(find . -name '*.c' -not -path './.git/*')\n"
        '            if [ -z "$sources" ]; then\n'
        '              echo "No C source files found" >&2\n'
        "              exit 1\n"
        "            fi\n"
        "            gcc -Wall -Wextra $sources -o app\n"
        "          fi\n"
    ),
    "cpp": _CI_HEADER
    + (
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - name: Install g++ and cmake\n"
        "        run: sudo apt-get update && sudo apt-get install -y g++ cmake make\n"
        "      - name: Build with CMake or g++\n"
        "        run: |\n"
        "          if [ -f CMakeLists.txt ]; then\n"
        "            cmake -B build && cmake --build build\n"
        "          elif [ -f Makefile ]; then\n"
        "            make\n"
        "          else\n"
        "            sources=$(find . \\( -name '*.cpp' -o -name '*.cc' -o -name '*.cxx' \\)"
        " -not -path './.git/*')\n"
        '            if [ -z "$sources" ]; then\n'
        '              echo "No C++ source files found" >&2\n'
        "              exit 1\n"
        "            fi\n"
        "            g++ -std=c++17 -Wall -Wextra $sources -o app\n"
        "          fi\n"
    ),
    "csharp": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-dotnet@v4\n"
        "        with:\n"
        '          dotnet-version: "8.0.x"\n'
        "      - name: Restore dependencies\n"
        "        run: dotnet restore\n"
        "      - name: Build\n"
        "        run: dotnet build --no-restore\n"
        "      - name: Run tests\n"
        "        run: dotnet test --no-build --verbosity normal\n"
    ),
    "go": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-go@v5\n"
        "        with:\n"
        '          go-version: "1.22"\n'
        "      - name: Run tests\n"
        "        run: go test ./...\n"
    ),
    "rust": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: dtolnay/rust-toolchain@stable\n"
        "      - name: Run tests\n"
        "        run: cargo test\n"
    ),
    "ruby": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: ruby/setup-ruby@v1\n"
        "        with:\n"
        '          ruby-version: "3.3"\n'
        "          bundler-cache: true\n"
        "      - name: Run tests\n"
        "        run: |\n"
        "          if [ -d spec ]; then bundle exec rspec; else bundle exec rake test; fi\n"
    ),
    "php": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: shivammathur/setup-php@v2\n"
        "        with:\n"
        '          php-version: "8.3"\n'
        "      - name: Install dependencies\n"
        "        run: |\n"
        "          if [ -f composer.json ]; then\n"
        "            composer install --no-interaction --prefer-dist\n"
        "          fi\n"
        "      - name: Run tests\n"
        "        run: |\n"
        "          if [ -x vendor/bin/phpunit ]; then\n"
        "            vendor/bin/phpunit\n"
        "          else\n"
        "            find . -name '*.php' -not -path './vendor/*' -exec php -l {} +\n"
        "          fi\n"
    ),
    "swift": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: macos-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - name: Run tests\n"
        "        run: swift test\n"
    ),
    "dart": _CI_HEADER
    + (
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: dart-lang/setup-dart@v1\n"
        "      - name: Install dependencies\n"
        "        run: dart pub get\n"
        "      - name: Analyze\n"
        "        run: dart analyze\n"
        "      - name: Run tests\n"
        "        run: dart test\n"
    ),
    "static": _CI_HEADER
    + (
        "jobs:\n"
        "  validate:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-node@v4\n"
        "        with:\n"
        '          node-version: "22"\n'
        "      - name: Validate static files exist\n"
        "        run: |\n"
        '          test -n "$(find . -name \'*.html\' -not -path \'./.git/*\' | head -n 1)"\n'
        "      - name: Check JS syntax\n"
        "        run: |\n"
        "          for f in $(find . -name '*.js' -not -path './.git/*'); do\n"
        '            node --check "$f"\n'
        "          done\n"
        "      - name: Check HTML syntax\n"
        "        run: |\n"
        '          python3 -c "from html.parser import HTMLParser; '
        "from pathlib import Path; "
        "[HTMLParser().feed(p.read_text(encoding='utf-8')) "
        "for p in Path('.').rglob('*.html') if '.git' not in p.parts]\"\n"
    ),
}


class FileManifestEntry(BaseModel):
    """Single file entry in the two-stage generation fallback manifest."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1)
    purpose: str = ""


class CodeManifest(BaseModel):
    """Lightweight manifest used when single-call code generation truncates."""

    model_config = ConfigDict(extra="ignore")

    branch_name: str = Field(min_length=1)
    commit_message: str = Field(min_length=1)
    pr_title: str = Field(min_length=1)
    pr_body: str = ""
    files: list[FileManifestEntry] = Field(default_factory=list)


class GeneratedCodePlan(BaseModel):
    """Structured code change produced for an approved implementation plan."""

    model_config = ConfigDict(extra="ignore")

    branch_name: str = Field(min_length=1)
    commit_message: str = Field(min_length=1)
    pr_title: str = Field(min_length=1)
    pr_body: str = ""
    files: dict[str, str] = Field(default_factory=dict)
    ci_workflow_yaml: str = ""


# --------------------------------------------------------------------- helpers
def _file_language_scores(files: dict[str, str]) -> dict[str, int]:
    """Score existing repository files against known language signals."""
    scores: dict[str, int] = dict.fromkeys(SUPPORTED_LANGUAGES, 0)
    for raw_path in files:
        path = PurePosixPath(raw_path.replace("\\", "/"))
        filename = path.name.lower()
        suffix = path.suffix.lower()
        parts_lower = [part.lower() for part in path.parts]
        for lang in SUPPORTED_LANGUAGES:
            scores[lang] += _MANIFEST_WEIGHTS.get(lang, {}).get(filename, 0)
            scores[lang] += _EXTENSION_WEIGHTS.get(lang, {}).get(suffix, 0)
            project_weights = _PROJECT_SUFFIX_WEIGHTS.get(lang, {})
            scores[lang] += project_weights.get(suffix, 0)
            for part in parts_lower[:-1]:
                part_suffix = PurePosixPath(part).suffix
                scores[lang] += project_weights.get(part_suffix, 0)
    return scores


def _detect_language(files: dict[str, str], plan_text: str) -> str:
    """Detect the target repository language from files, plan text, or domain.

    Priority order:
    1. Existing repository manifests, project files, and source extensions.
    2. Explicit language, framework, or toolchain mentions in ``plan_text``.
    3. Application-domain cues in ``plan_text`` (e.g., ``android`` -> ``java``,
       ``ios`` -> ``swift``, ``flutter`` -> ``dart``, ``unity`` -> ``csharp``,
       ``embedded`` -> ``c``, ``machine learning`` / ``ai`` -> ``python``).
    4. Fallback to ``"python"`` when no signal is present.
    """
    file_scores = _file_language_scores(files)
    if max(file_scores.values(), default=0) > 0:
        return max(SUPPORTED_LANGUAGES, key=lambda lang: file_scores[lang])

    text = plan_text or ""
    explicit_scores = {
        lang: len(_PLAN_LANGUAGE_PATTERNS[lang].findall(text))
        for lang in SUPPORTED_LANGUAGES
    }
    if max(explicit_scores.values(), default=0) > 0:
        return max(SUPPORTED_LANGUAGES, key=lambda lang: explicit_scores[lang])

    domain_scores = {
        lang: len(pattern.findall(text))
        for lang, pattern in _DOMAIN_LANGUAGE_PATTERNS.items()
    }
    if max(domain_scores.values(), default=0) > 0:
        return max(SUPPORTED_LANGUAGES, key=lambda lang: domain_scores.get(lang, 0))

    return "python"


def _build_ci_workflow(language: str) -> str:
    """Return a GitHub Actions workflow YAML template for ``language``."""
    normalized = (language or "").strip().lower()
    if normalized not in _CI_WORKFLOWS:
        allowed = ", ".join((*SUPPORTED_LANGUAGES, "static"))
        raise ValueError(f"Unsupported language {language!r}; expected one of: {allowed}")
    return _CI_WORKFLOWS[normalized]


def _has_filename(files: dict[str, str], target: str) -> bool:
    return any(PurePosixPath(p.replace("\\", "/")).name.lower() == target for p in files)


def _is_static_web_project(files: dict[str, str]) -> bool:
    """True when files form a static HTML/CSS/JS site with no package manager manifest."""
    if _has_filename(files, "package.json") or _has_filename(files, "requirements.txt"):
        return False
    if _has_filename(files, "pyproject.toml"):
        return False
    other_manifests = {
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "cargo.toml",
        "gemfile",
        "composer.json",
        "package.swift",
        "pubspec.yaml",
        "cmakelists.txt",
    }
    has_html_or_css = False
    for raw_path in files:
        path = PurePosixPath(raw_path.replace("\\", "/"))
        if path.name.lower() in other_manifests or path.suffix.lower() in {".csproj", ".sln"}:
            return False
        if path.suffix.lower() in {".html", ".htm", ".css"}:
            has_html_or_css = True
    return has_html_or_css


def _uses_npm(workflow_yaml: str) -> bool:
    lowered = workflow_yaml.lower()
    return any(cmd in lowered for cmd in ("npm install", "npm ci", "npm test"))


def _slugify(value: str, *, fallback: str = "change", max_length: int = 48) -> str:
    slug = _SLUG_RE.sub("-", value.lower()).strip("-")
    if not slug:
        return fallback
    return slug[:max_length].rstrip("-") or fallback


def _extract_plan(state: dict[str, Any]) -> tuple[PlanArtifact | None, str]:
    """Extract a structured ``PlanArtifact`` (if valid) and flat plan text."""
    raw_plan = state.get("plan")
    if raw_plan is None:
        raw_plan = state.get("plan_artifact")

    artifact: PlanArtifact | None = None
    sections: list[str] = []

    if isinstance(raw_plan, PlanArtifact):
        artifact = raw_plan
    elif isinstance(raw_plan, dict):
        try:
            artifact = PlanArtifact.model_validate(raw_plan)
        except ValueError:
            sections.append(json.dumps(raw_plan, indent=2, default=str))
    elif isinstance(raw_plan, str) and raw_plan.strip():
        sections.append(raw_plan.strip())

    if artifact is not None:
        sections.append(f"Epic: {artifact.epic_title}")
        if artifact.jira_issue_key:
            sections.append(f"Jira: {artifact.jira_issue_key}")
        if artifact.implementation_steps:
            steps = "\n".join(f"- {step}" for step in artifact.implementation_steps)
            sections.append(f"Implementation Steps:\n{steps}")
        for story in artifact.user_stories:
            story_lines = [f"Story: {story.summary}"]
            if story.description:
                story_lines.append(story.description)
            if story.acceptance_criteria:
                story_lines.extend(f"* {item}" for item in story.acceptance_criteria)
            sections.append("\n".join(story_lines))

    requirement = str(state.get("requirement", "") or "").strip()
    if requirement:
        sections.append(f"Requirement: {requirement}")

    tasks = state.get("tasks")
    if isinstance(tasks, list) and tasks:
        sections.append("Tasks:\n" + "\n".join(f"- {task}" for task in tasks))
    elif isinstance(tasks, str) and tasks.strip():
        sections.append(f"Tasks:\n{tasks.strip()}")

    clarifications = str(state.get("clarifications", "") or "").strip()
    if clarifications:
        sections.append(f"Clarifications: {clarifications}")

    review_comments = str(state.get("review_comments", "") or "").strip()
    if review_comments:
        sections.append(f"Review Comments: {review_comments}")

    return artifact, "\n\n".join(sections).strip() or "Implement approved change"


def _stub_file_for_language(language: str, title: str, slug: str) -> tuple[str, str]:
    """Build a small, valid, deterministic source stub for offline dry runs."""
    safe_title = title.replace('"', "'").replace("\n", " ").strip() or "Approved change"
    snake = slug.replace("-", "_")
    stubs: dict[str, tuple[str, str]] = {
        "node": (
            f"src/{slug}.js",
            f"/** Auto-generated dry-run stub for: {safe_title} */\n"
            "function describeChange() {\n"
            f'  return "{safe_title}";\n'
            "}\n\n"
            "module.exports = { describeChange };\n",
        ),
        "typescript": (
            f"src/{slug}.ts",
            f"/** Auto-generated dry-run stub for: {safe_title} */\n"
            "export function describeChange(): string {\n"
            f'  return "{safe_title}";\n'
            "}\n",
        ),
        "java": (
            "src/GeneratedChange.java",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "public class GeneratedChange {\n"
            "    public static String describe() {\n"
            f'        return "{safe_title}";\n'
            "    }\n"
            "}\n",
        ),
        "kotlin": (
            "src/GeneratedChange.kt",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "object GeneratedChange {\n"
            f'    fun describe(): String = "{safe_title}"\n'
            "}\n",
        ),
        "c": (
            f"src/{snake}.c",
            f"/* Auto-generated dry-run stub for: {safe_title} */\n"
            "const char *describe_change(void) {\n"
            f'    return "{safe_title}";\n'
            "}\n",
        ),
        "cpp": (
            f"src/{snake}.cpp",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "const char* describe_change() {\n"
            f'    return "{safe_title}";\n'
            "}\n",
        ),
        "csharp": (
            "src/GeneratedChange.cs",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "public static class GeneratedChange\n"
            "{\n"
            f'    public static string Describe() => "{safe_title}";\n'
            "}\n",
        ),
        "go": (
            f"internal/{snake}.go",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "package internal\n\n"
            "func DescribeChange() string {\n"
            f'\treturn "{safe_title}"\n'
            "}\n",
        ),
        "rust": (
            f"src/{snake}.rs",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "pub fn describe_change() -> &'static str {\n"
            f'    "{safe_title}"\n'
            "}\n",
        ),
        "ruby": (
            f"lib/{snake}.rb",
            f"# Auto-generated dry-run stub for: {safe_title}\n"
            "def describe_change\n"
            f'  "{safe_title}"\n'
            "end\n",
        ),
        "php": (
            f"src/{snake}.php",
            "<?php\n"
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "function describeChange(): string {\n"
            f'    return "{safe_title}";\n'
            "}\n",
        ),
        "swift": (
            "Sources/GeneratedChange.swift",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "public func describeChange() -> String {\n"
            f'    return "{safe_title}"\n'
            "}\n",
        ),
        "dart": (
            f"lib/{snake}.dart",
            f"// Auto-generated dry-run stub for: {safe_title}\n"
            "String describeChange() {\n"
            f'  return "{safe_title}";\n'
            "}\n",
        ),
    }
    return stubs.get(
        language,
        (
            f"src/{snake}.py",
            f'"""Auto-generated dry-run stub for: {safe_title}."""\n\n\n'
            "def describe_change() -> str:\n"
            f'    return "{safe_title}"\n',
        ),
    )


def _format_repo_context(repo_files: dict[str, str]) -> str:
    """Format existing files into a size-bounded context block for the LLM."""
    if not repo_files:
        return "(repository has no readable text files)"
    chunks: list[str] = []
    total = 0
    for path in sorted(repo_files):
        content = repo_files[path]
        snippet = content[:_MAX_PROMPT_FILE_CHARS]
        if len(content) > _MAX_PROMPT_FILE_CHARS:
            snippet += "\n... [truncated]"
        block = f"### {path}\n{snippet}"
        if total + len(block) > _MAX_TOTAL_CONTEXT_CHARS:
            chunks.append("... [remaining files omitted]")
            break
        chunks.append(block)
        total += len(block)
    return "\n\n".join(chunks)


# ----------------------------------------------------------------------- agent
class CodeAgent:
    """Generates code changes from an approved plan and opens a pull request.

    Args:
        github: Optional pre-built :class:`GitHubAdapter`. Defaults to creating
            one configured with ``settings`` and ``dry_run``.
        settings: Injected settings; falls back to cached global settings.
        dry_run: When true, generates deterministic file changes offline and
            never calls an LLM.
        llm: Optional pre-built :class:`OpenRouterClient` (used by tests).
    """

    def __init__(
        self,
        github: GitHubAdapter | None = None,
        settings: Settings | None = None,
        dry_run: bool = False,
        llm: OpenRouterClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.dry_run = dry_run
        self.github = (
            github
            if github is not None
            else GitHubAdapter(settings=self.settings, dry_run=self.dry_run)
        )
        self._llm = llm

    @property
    def llm(self) -> OpenRouterClient:
        """Lazily build the OpenRouter client so dry runs never construct it."""
        if self._llm is None:
            if self.dry_run:
                raise RuntimeError("dry_run mode never builds an OpenRouterClient")
            self._llm = OpenRouterClient(settings=self.settings)
        return self._llm

    @llm.setter
    def llm(self, client: OpenRouterClient | None) -> None:
        self._llm = client

    def run(self, state: dict[str, Any]) -> PullRequestArtifact:
        """Turn the approved plan in ``state`` into a branch and pull request."""
        repo_url = str(state.get("repo_url", "") or "").strip()
        plan_artifact, plan_text = _extract_plan(state)
        repo_files = self.github.read_repo_files(repo_url)
        detected_language = _detect_language(repo_files, plan_text)

        if self.dry_run:
            code_plan = self._build_dry_run_plan(plan_artifact, plan_text, detected_language)
        else:
            code_plan = self._generate_with_llm(plan_text, repo_files, detected_language)

        files = dict(code_plan.files)
        combined_files = {**repo_files, **files}
        ci_language = _detect_language(combined_files, plan_text)
        has_package_json = _has_filename(combined_files, "package.json")
        is_static_web = _is_static_web_project(combined_files)
        if is_static_web:
            candidate_ci = files.get(CI_WORKFLOW_PATH, "") or code_plan.ci_workflow_yaml
            if not candidate_ci.strip() or _uses_npm(candidate_ci):
                files[CI_WORKFLOW_PATH] = _build_ci_workflow("static")
            elif not files.get(CI_WORKFLOW_PATH, "").strip():
                files[CI_WORKFLOW_PATH] = code_plan.ci_workflow_yaml
        elif not files.get(CI_WORKFLOW_PATH, "").strip():
            custom_ci = code_plan.ci_workflow_yaml.strip()
            if custom_ci and (has_package_json or not _uses_npm(custom_ci)):
                files[CI_WORKFLOW_PATH] = code_plan.ci_workflow_yaml
            elif ci_language == "node" and not has_package_json:
                files[CI_WORKFLOW_PATH] = _build_ci_workflow("static")
            else:
                files[CI_WORKFLOW_PATH] = _build_ci_workflow(ci_language)

        branch_name = self.github.create_branch(
            code_plan.branch_name.strip(), repo_url=repo_url
        )
        commit_sha = self.github.commit_files(
            branch_name, files, code_plan.commit_message.strip(), repo_url=repo_url
        )
        pr_url = self.github.open_pull_request(
            branch_name,
            code_plan.pr_title.strip(),
            code_plan.pr_body.strip(),
            repo_url=repo_url,
        )

        changed_paths = ", ".join(sorted(files))
        sha_suffix = f" [commit {commit_sha[:8]}]" if commit_sha else ""
        diff_summary = (
            f"Updated {len(files)} file(s) ({changed_paths}) "
            f"for {ci_language}{sha_suffix}"
        )

        return PullRequestArtifact(
            branch_name=branch_name,
            pr_url=pr_url,
            diff_summary=diff_summary,
            ci_status="pending",
        )

    def run_coding(self, state: AgentOpsState) -> PullRequestArtifact:
        """Satisfy :class:`~shared.interfaces.CodeAgentProtocol`."""
        return self.run(dict(state))

    # --------------------------------------------------------------- internals
    @staticmethod
    def _build_dry_run_plan(
        plan: PlanArtifact | None,
        plan_text: str,
        language: str,
    ) -> GeneratedCodePlan:
        title = (
            plan.epic_title
            if plan is not None
            else (plan_text.splitlines()[0].removeprefix("Requirement:").strip()[:80])
        )
        slug = _slugify(title, fallback="approved-change")
        if plan is not None and plan.jira_issue_key:
            key_slug = _slugify(plan.jira_issue_key, max_length=20)
            branch_name = f"feat/{key_slug}-{slug}"
            pr_title = f"[{plan.jira_issue_key}] {title}"
        else:
            branch_name = f"feat/{slug}"
            pr_title = title

        stub_path, stub_content = _stub_file_for_language(language, title, slug)
        body_lines = [
            f"Automated dry-run pull request for **{title}** ({language}).",
            "",
            "### Plan Summary",
            plan_text,
        ]
        return GeneratedCodePlan(
            branch_name=branch_name,
            commit_message=f"feat: {title[:72]}",
            pr_title=pr_title,
            pr_body="\n".join(body_lines),
            files={stub_path: stub_content},
        )

    def _generate_with_llm(
        self,
        plan_text: str,
        repo_files: dict[str, str],
        language: str,
    ) -> GeneratedCodePlan:
        has_existing_source = max(_file_language_scores(repo_files).values(), default=0) > 0
        language_guidance = (
            f"The existing repository appears to use {language}; follow the repository's "
            "established language(s) and conventions (including multi-language setups)."
            if has_existing_source
            else (
                "The repository has no existing source files. If the plan does not explicitly "
                "specify a language, infer the best-fit language(s) from the application domain "
                "(e.g., AI/ML -> Python, Android -> Java/Kotlin, iOS -> Swift, Flutter -> Dart, "
                "enterprise/Unity -> C#, cloud CLI/API -> Go/Rust, embedded/systems -> C/C++, "
                "web app -> TypeScript/Node). You may choose any programming language in the "
                "world or combine multiple languages when appropriate."
            )
        )
        context = _format_repo_context(repo_files)
        prompt = (
            "You are the AgentOps Code Agent. Implement the approved plan below.\n"
            f"{language_guidance}\n"
            "Return a concise branch_name (e.g. feat/short-slug), commit_message, "
            "pr_title, pr_body, a files dict mapping relative file paths to their "
            "complete updated contents, and ci_workflow_yaml containing a complete, "
            "valid GitHub Actions workflow YAML for `.github/workflows/ci.yml` tailored "
            "to whatever language(s) and toolchain(s) you wrote (including multi-language "
            "repos). "
            "If you generate or update a GitHub Actions workflow (.github/workflows/*.yml), "
            "always use current LTS runtimes compatible with Ubuntu 26.04 (ubuntu-latest): "
            "Python ['3.11', '3.12'] (never 3.9 or older), Node.js ['20', '22'] (never 16 or 18), "
            "Java '21' or '17' (never 8), Go '1.24', and set strategy.fail-fast: false.\n"
            "Every generated project—regardless of language (HTML/JS, Python, Node.js, "
            "Java, C/C++, Go, etc.)—MUST include a complete, multi-stage production "
            "Dockerfile at the repository root exposing the app's HTTP port with EXPOSE "
            "<port> (or running the compiled binary/server if non-HTTP) so CI/CD never "
            "needs to guess the stack.\n"
            "Only modify or add files needed for the plan. Do not include secrets "
            "or credentials.\n\n"
            f"## Approved Plan\n{plan_text}\n\n"
            f"## Existing Repository Files\n{context}"
        )
        try:
            return self.llm.structured(
                prompt,
                GeneratedCodePlan,
                task="plan",
            )
        except StructuredOutputError:
            return self._generate_two_stage(plan_text, repo_files, language_guidance)

    def _generate_two_stage(
        self,
        plan_text: str,
        repo_files: dict[str, str],
        language_guidance: str,
    ) -> GeneratedCodePlan:
        """Fallback when single-response JSON truncates: manifest first, then per-file."""
        context = _format_repo_context(repo_files)
        manifest_prompt = (
            "You are the AgentOps Code Agent. Plan the files needed to implement the "
            "approved plan below.\n"
            f"{language_guidance}\n"
            "Return ONLY a lightweight manifest with branch_name, commit_message, "
            "pr_title, pr_body, and files (a list of {path, purpose} objects). "
            "MUST include a root `Dockerfile` entry in files (complete, multi-stage "
            "production Dockerfile exposing the app's HTTP port or running the compiled "
            "binary/server). Do NOT include file contents in this step.\n\n"
            f"## Approved Plan\n{plan_text}\n\n"
            f"## Existing Repository Files\n{context}"
        )
        manifest = self.llm.structured(
            manifest_prompt,
            CodeManifest,
            task="plan",
        )
        generated_files: dict[str, str] = {}
        manifest_listing = "\n".join(
            f"- {entry.path}: {entry.purpose}" for entry in manifest.files
        )
        for entry in manifest.files:
            rel_path = entry.path.replace("\\", "/").lstrip("/").strip()
            if not rel_path or ".." in PurePosixPath(rel_path).parts:
                continue
            file_prompt = (
                f"Generate the complete contents for `{rel_path}`.\n"
                f"Purpose: {entry.purpose}\n"
                f"Project files:\n{manifest_listing}\n\n"
                f"## Approved Plan\n{plan_text}\n\n"
                "Reply with ONLY the raw file content (no commentary)."
            )
            raw_content = self.llm.complete(file_prompt, task="plan")
            generated_files[rel_path] = strip_markdown_fences(raw_content) + "\n"

        return GeneratedCodePlan(
            branch_name=manifest.branch_name,
            commit_message=manifest.commit_message,
            pr_title=manifest.pr_title,
            pr_body=manifest.pr_body,
            files=generated_files,
        )


def code_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph-compatible node that runs :class:`CodeAgent`.

    Defaults to ``dry_run=True`` when ``state.get("dry_run")`` is truthy or
    when no live OpenRouter API key is configured.
    """
    settings = get_settings()
    api_key = (settings.openrouter_api_key or "").strip()
    missing_api_key = not api_key or api_key == DEFAULT_OPENROUTER_API_KEY
    dry_run = bool(state.get("dry_run")) or missing_api_key
    agent = CodeAgent(settings=settings, dry_run=dry_run)
    artifact = agent.run(state)
    return {"pr_artifact": artifact.model_dump()}
