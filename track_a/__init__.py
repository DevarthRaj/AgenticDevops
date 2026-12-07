"""Track A: orchestration, planning and human-in-the-loop governance.

Track A owns the workflow state machine, the Plan Agent, the Jira integration
and the HITL approval UI. It consumes Track B/C capabilities strictly through
the protocols in :mod:`shared.interfaces` and never imports their code.

Module roadmap:

* M2 - LangGraph orchestrator + SQLite checkpointer (``graph.py``)
* M3 - Plan Agent + Jira sync (``plan_agent.py``, ``jira_client.py``)
* M4 - HITL approval UI for the three gates (``hitl/``)

Nothing in this package may import ``openai`` directly; all inference goes
through :class:`shared.llm_client.OpenRouterClient`.
"""

from __future__ import annotations

__all__: list[str] = []
