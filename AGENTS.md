# AGENTS.md

Instructions for AI coding agents working in this repository.

**`Team_Instruction.md` (one level up, at `../Team_Instruction.md`) is the
normative team document.** This file is the machine-facing summary. If the two
disagree, the team document wins — and say so instead of guessing.

---

## 1. What this project is

AgentOps: a human-in-the-loop, multi-agent framework for DevOps automation.
Three tracks on three separate laptops, integrated once at the end.

| Track | Owner | Folder | Scope |
|---|---|---|---|
| A | Devarth Raj (MAC23CS022) | `track_a/` | Orchestrator, Plan Agent, Jira sync, HITL approval UI |
| B | *unassigned — TBD* | `track_b/` | Code Agent, GitHub adapter, CI/CD workflows, deployment executor |
| C | *unassigned — TBD* | `track_c/` | Instrumented sample microservice, OTel/Prometheus/Grafana, Monitoring Agent |
| — | shared | `shared/` | Data contracts, protocol interfaces, config, OpenRouter client |

`shared/` is a **top-level contract package owned by the system**, not Track A's
private code. Track A holds the write lock only to serialize merges.

## 2. Current state

- **Module 1 complete and frozen:** `shared/config.py`, `shared/schemas.py`,
  `shared/interfaces.py`, `shared/llm_client.py`, `shared/__init__.py`.
- **39 tests pass**, `ruff check .` is clean. Keep both true.
- **Next work:** Track A Module 2 — LangGraph state machine + SQLite checkpointer.
- `track_b/` and `track_c/` do not exist yet; their owners create them.

## 3. Commands

The venv is uv-managed and has **no `pip` inside it**. Always use this interpreter:

```powershell
# from the repository root (the folder containing this file)
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest tests/test_shared.py -q   # one file

# only if dependencies change
uv pip install -r requirements.txt
```

Expected baseline output: `All checks passed!` and `39 passed`.
If the baseline is red before you start, report it; do not "fix" it by editing
someone else's module.

## 4. Non-negotiable architecture rules

1. **No cross-track imports.** `track_a` may import `shared`; never `track_b` or
   `track_c`. The same holds for B and C. Runtime wiring happens only in a
   composition root (`track_a/main.py` once it exists).
2. **`shared/` imports nothing from any `track_*`.** Keep it that way.
3. **Standalone mode must always work.** `settings.agentops_mode` defaults to
   `"standalone"`; the system must run end-to-end with local stubs, no Jira, no
   GitHub, no Docker, no network.
4. **All LLM inference goes through `shared.llm_client.OpenRouterClient`.**
   Never instantiate `openai.OpenAI` elsewhere. Always pass `max_tokens`;
   `task="fast"` for triage/routing, `task="plan"` for planning/coding.
5. **Config comes from `shared.config.Settings`.** No hardcoded URLs, keys,
   ports or model names. Reserved ports live in `Team_Instruction.md` §6.
6. **Contracts change additively only.** New fields go at the bottom of the
   model with a default. Renaming, removing or re-ordering fields needs team
   agreement first.
7. **Tests are offline.** Mock the OpenAI SDK, Jira, GitHub, Prometheus.
   Follow the injectable-client pattern in `tests/test_shared.py`.
8. **Do not bulk-format.** Never run `ruff format .`, `--fix`, or bulk renames
   across the repo. Only the files you changed.

## 5. Conventions

- Python **3.10+** syntax target even though the dev venv is 3.12: `X | None`,
  `list[str]`, no `StrEnum`, no `tomllib`, no 3.11+ stdlib.
- Pydantic **v2** only: `model_config`, `model_validate_json`, `Field(default_factory=list)`.
- Enums used across tracks are `(str, Enum)` so JSON round-trips and
  `risk_level == "high"` works.
- Orchestrator state is `shared.schemas.AgentOpsState`, a `TypedDict` with
  `total=False`, so nodes may return partial updates.
- Protocol methods in `shared/interfaces.py` are **synchronous**. Keep an async
  core private if you need one.
- Full type hints on public functions; docstrings explain *why*.
- Commit style: `feat(track_a): ...`, `test(track_b): ...`, `fix(track_c): ...`,
  `chore(deps): ...`. One intent per commit; never mix `shared/` and a track.

## 6. Where to put things

| You are adding | Put it in |
|---|---|
| Track A product code | `track_a/` |
| Shared-contract tests | `tests/test_shared.py` |
| Track A tests | `tests/test_track_a_*.py` |
| Track B tests | `tests/test_track_b_*.py` |
| Track C tests | `tests/test_track_c_*.py` |
| A new dependency | `requirements.txt`, pinned, in its own `chore(deps)` commit |

Do not create `tests/conftest.py` — it is a shared file and will conflict. Use
fixtures defined in your own test module.

## 7. Never touch

- `.venv/`, `.env`, `*.db`, `.pytest_cache/`, `.ruff_cache/` — local only.
- `track_b/`, `track_c/` — owned by their authors.
- `shared/` — write only if you are Track A, and announce it first.
- Other people's test files.

## 8. Environment gotchas (this repo has been bitten before)

- **PowerShell here-strings corrupt files.** A previous `@"..."@` invocation
  left literal `@"` / `"@ | Out-File` text inside `.env` and `.gitignore`, and
  wrote `requirements.txt` as UTF-16LE (pip/ruff then fail with weird errors).
  Prefer the editor tooling for file writes; if you must use PowerShell, write
  with `[System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))`
  and verify the first bytes are not `FF FE`.
- `pytest` collects from `tests/` (configured in `pyproject.toml`) with
  `pythonpath = ["."]`, so `import shared` and `import track_a` work from the
  repo root. Run pytest from the repo root.
- Windows paths in code: use `pathlib.Path`, not string concatenation.

## 9. Definition of done for any change

- [ ] `ruff check .` clean, `pytest -q` green (or red only for reasons I explain)
- [ ] No cross-track imports introduced
- [ ] Works in `standalone` mode
- [ ] Tests added/updated, offline
- [ ] No secrets, `.db`, caches, or generated artifacts staged
- [ ] `shared/` changes: additive, defaulted, announced, changelog row appended
