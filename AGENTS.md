# AGENTS.md

Instructions and living progress tracker for AI coding agents and team members working in this repository.

**Development & Integration Mandate:** All building and testing in this repository **must first be done in an isolated manner** within each track's assigned directories using mocked dependencies and standalone fallbacks. Cross-track integration will be performed **later** only after every track passes its isolated module tests and linting checks against the shared contracts in `shared/`.

---

## 1. Track Progress & Branch Commit Logs (Update After Every Commit)

> **Mandatory Rule:** Each member (or their AI coding agent) must update their track's section below whenever changes are committed to their branch, recording the latest commit, files modified, and what has been completed.

### Track A — Workflow, Conversation & Shared Memory
- **Member:** Devarth Raj (`MAC23CS022`)
- **Branch:** `<enter-branch-name, e.g. track-a>`
- **Latest Commit:** `<commit-hash / date> — <commit-message>`
- **Completed Changes:**
  - **Module 1 (`shared/`):** Implemented `shared/config.py`, `shared/schemas.py`, `shared/interfaces.py`, `shared/llm_client.py`, and `shared/__init__.py` (39 passing unit tests in `tests/test_shared.py`).
  - **Module 2 (`integrations/jira_client.py`):** Implemented `JiraAdapter` with explicit `dry_run=True` for offline use, Epic/Story/Incident creation, status transitions, audit comments, and offline tests (`tests/test_jira_client.py`).
  - **Module 3 (`shared/memory/`):** Implemented `schemas.py` (`ContextEntry`, `StreamEvent`, `StreamEventType`, `StreamMessage`), `store.py` (`MemoryBackend` protocol, `InMemoryBackend`, `RedisMemoryBackend`, `SharedMemoryClient`, `build_backend`), key namespacing (`agentops:run:{run_id}:context:{agent_id}:{key}`), mandatory context TTLs, secret-field rejection, typed stream publish/read/pending/ack with no stream TTLs, and `redis>=5.0.0` + `redis_url`/`memory_context_ttl_seconds` settings. 31 offline tests in `tests/test_shared_memory.py` (93 total).
  - **Module 4:** Added SQLite workflow, event, gate and context storage, restart replay and snapshot recovery, and an offline environment template. Seven new offline tests in tests/test_orchestrator_persistence.py (100 total).
  - **Module 5:** Added conversation intake, scoped planning context, clarification and Jira sync with a standalone fallback. Three new offline tests in tests/test_plan_agent.py (103 total).
  - **Module 6:** Added the SQLite-checkpointed LangGraph workflow, offline delivery stubs, FastAPI dashboard, and floating clarification and approval cards. Six new offline graph and API tests (109 total).
- **Current Status / Next Step:**
  - Modules 4-6 verified in isolation. The full offline suite has 109 passing tests and Ruff is clean. Cross-track integration remains a separate step.

### Track B — Code, CI/CD & Delivery
- **Member:** `<Member Name & Roll No>`
- **Branch:** `<enter-branch-name, e.g. track-b>`
- **Latest Commit:** `<commit-hash / date> — <commit-message>`
- **Completed Changes:**
  - Implemented `integrations/github_client.py` (`GitHubAdapter` and `GitHubIntegrationError`) with `_parse_repo_name`, `read_repo_files`, `create_branch`, `commit_files`, `open_pull_request`, `get_ci_status`, `merge_pull_request`, and deterministic offline `dry_run=True` fallback (also active when `github_token` is unset).
  - Added offline pytest unit tests in `tests/test_github_client.py` covering `_parse_repo_name` (valid and invalid inputs) and all 6 adapter methods in `dry_run=True` mode.
  - Implemented `agents/code_agent/coder.py` and `agents/code_agent/__init__.py` (`GeneratedCodePlan` with `ci_workflow_yaml`, `_detect_language`, `_build_ci_workflow`, `CodeAgent`, and LangGraph-compatible `code_node`), using `shared/llm_client.py` in live mode (domain-based language selection + custom `.github/workflows/ci.yml` for any single- or multi-language repo), deterministic offline stubs/templates across 14 languages (`python`, `node`, `typescript`, `java`, `kotlin`, `c`, `cpp`, `csharp`, `go`, `rust`, `ruby`, `php`, `swift`, `dart`) with domain-keyword inference in `dry_run=True` mode, CI precedence (`files[CI_WORKFLOW_PATH]` -> `ci_workflow_yaml` -> `_build_ci_workflow`), and `CodeAgentProtocol` compatibility via `run_coding`.
  - Added offline pytest unit tests in `tests/test_code_agent.py` covering file/explicit/domain language detection across all 14 languages, YAML-validated CI templates, `GeneratedCodePlan`, `CodeAgent.run()` in `dry_run=True` and mocked live mode (including custom `ci_workflow_yaml` for Rust/Go/Elixir and precedence rules), `CodeAgentProtocol` conformance, and `code_node(state)`.
  - Implemented `agents/cicd_agent/pipeline.py` and `agents/cicd_agent/__init__.py` (`CicdAgent`, `cicd_node`, and `deploy_node`) with single-check offline validation, configurable live CI polling (`poll_interval_seconds`, `max_polls`), PR merging with failure guard, deterministic dry-run deployment metadata, opt-in live Docker build/run, and `CicdAgentProtocol` compatibility via `run_validation`/`run_deployment`. `deploy_node` writes `"deployment"` to match `AgentOpsState` in `shared/schemas.py`.
  - Added offline pytest unit tests in `tests/test_cicd_agent.py` covering `CicdAgentProtocol` conformance, pass/fail/poll/timeout validation, `retry_count` updates in `cicd_node`, `dry_run=True` defaulting, PR merge success/failure handling, `deploy_node` state output, and mocked live Docker deployment.
  - **Commit 4 (End-to-End Track B Graph Integration):** Extended `AgentOpsState` and `initial_state` in `shared/schemas.py` with `repo_url`, `pr_artifact`, and `dry_run` (keeping `tests/test_shared.py` in sync); wired real `code_node`, `cicd_node`, and `deploy_node` into `orchestrator/graph.py` with bounded CI retry routing; added optional `repo_url` field to `hitl_dashboard/app.py` and `hitl_dashboard/dashboard.html`; and added end-to-end offline integration tests in `tests/test_track_b_integration.py`.
  - **Commit 5 (Two Track B Human Gates + Automatic `.env` GitHub Loading):** Added `github_token`, `github_repo`, and `docker_deploy_enabled` to `Settings` in `shared/config.py` and added `os.environ.get("GITHUB_TOKEN", "")` fallback in `GitHubAdapter.__init__`; split merge and deployment in `agents/cicd_agent/pipeline.py` with `CicdAgent.merge()`, `CicdAgent.deploy_release()`, and `merge_node` (keeping `CicdAgent.deploy()` backward-compatible and exporting `merge_node` and `deploy_node` from `agents/cicd_agent/__init__.py`); updated `orchestrator/graph.py` with two separate Track B human gates (`pr_merge_approval` after CI pass or max retries, then `merge_node` -> `deployment_approval` -> `deploy_node`, with merge rejection routing to `code` when feedback is given or `END` otherwise, and deployment rejection leaving the PR merged without deploying); surfaced `active_gate` (`plan_approval`, `pr_merge_approval`, `deployment_approval`) in `hitl_dashboard/app.py` and `hitl_dashboard/dashboard.html`; and updated `tests/test_github_client.py`, `tests/test_cicd_agent.py`, `tests/test_orchestrator_graph.py`, and `tests/test_track_b_integration.py`.
- **Current Status / Next Step:**
  - **All Track B tasks complete** (Commits 1–5 verified with the full pytest suite and Ruff). Two human gates protect Track B delivery: **Gate 1 (`pr_merge_approval`)** before `merge_node`, and **Gate 2 (`deployment_approval`)** before `deploy_node`. For live execution, install `PyGithub` and configure `GITHUB_TOKEN`, `GITHUB_REPO`, `OPENROUTER_API_KEY`, and optionally `DOCKER_DEPLOY_ENABLED=true` in `.env`.

### Track C — Monitoring, Observability & Evaluation
- **Member:** `<Member Name & Roll No>`
- **Branch:** `<enter-branch-name, e.g. track-c>`
- **Latest Commit:** `<commit-hash / date> — <commit-message>`
- **Completed Changes:**
  - `[PLACEHOLDER — List completed modules, files added/modified in sample_app/, observability/, agents/monitoring_agent/, integrations/, and tests passing]`
- **Current Status / Next Step:**
  - `[PLACEHOLDER — List current task or next isolated milestone]`

---

## 2. Repository Map & Ownership

```text
agentops/
├── orchestrator/          # Track A: State graph, routing, SQLite persistence & write-back worker
├── hitl_dashboard/        # Track A: Web UI/API for the 3 Human Approval Gates
├── agents/
│   ├── plan_agent/        # Track A: Requirement analysis & Jira ticket generator
│   ├── code_agent/        # Track B: Repo context reader, code writer, PR creator
│   ├── cicd_agent/        # Track B: GitHub Actions & Docker deployment controller
│   └── monitoring_agent/  # Track C: Prometheus/log anomaly detector & incident reporter
├── integrations/          # Jira/OpenRouter (Track A), GitHub/Docker (Track B), Prometheus (Track C)
├── shared/                # Track A: Shared Pydantic schemas, protocols, config, LLM client
│   └── memory/            # Track A: Redis context store and typed Redis Streams event client
├── sample_app/            # Track C: OpenTelemetry-instrumented target microservice
├── observability/         # Track C: docker-compose.yml, Prometheus & Grafana configs
├── .github/workflows/     # Track B: Automated CI/CD validation workflows
├── .env.example           # Track A: Shared environment variables template
└── requirements.txt       # Track A: Integrated Python dependencies
