# Track A — Orchestration, Planning & HITL Governance

Owner: **Devarth Raj** (MAC23CS022).
Compute profile: pure Python + SQLite + a light web UI — no Docker, no local GPU,
so it runs comfortably on the 8 GB laptop or any teammate's machine.

## Scope

| Module | Deliverable | Status |
|---|---|---|
| M2 | LangGraph state machine + SQLite checkpointer (`graph.py`) | not started |
| M3 | Plan Agent + Jira REST sync (`plan_agent.py`, `jira_client.py`) | not started |
| M4 | HITL approval UI, 3 gates (`hitl/`) | not started |

Module 1 (shared contracts) already landed in `shared/` and is frozen apart
from additive changes.

## Intended layout

```
track_a/
├── __init__.py
├── graph.py            # M2: Plan -> Gate 1 -> Code -> Validate -> Gate 2 -> Deploy -> Gate 3 -> Monitor
├── store.py            # M2: SQLite checkpointer wiring, thread_id <-> run mapping
├── plan_agent.py       # M3: PlanAgentProtocol implementation
├── jira_client.py      # M3: Jira REST adapter (ticket create/update)
├── hitl/               # M4: FastAPI app + templates for the three approval gates
├── stubs.py            # standalone-mode fake Track B/C agents
└── main.py             # composition root: the ONLY place tracks meet
```

`main.py` is the composition root. It is the single file allowed to decide,
based on `settings.agentops_mode`, whether the orchestrator receives stubs
(`standalone`) or the real Track B/C adapters (`integrated`).

## Rules for this package

1. **Imports:** `shared` only. No `track_b`, no `track_c`, no `openai`.
2. **Config:** read `settings` from `shared.config`; no hardcoded ports, URLs
   or model names.
3. **Model calls:** only through `shared.llm_client.OpenRouterClient`, always
   with an explicit `max_tokens`.
4. **State:** `shared.schemas.AgentOpsState` is the only shape that crosses a
   node boundary. Contracts never get redefined locally.
5. **Standalone first:** every module must be runnable with `AGENTOPS_MODE=standalone`
   and zero external services.
6. **Tests:** `tests/test_track_a_*.py` at the repository root, offline only.

## Verify

From `AgenticDevops/`:

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest -q
```
