"""Thin adapters for every external system. One file, one owner.

    jira_client.py    Track A  (Devarth Raj)   Jira REST: epics, stories, incidents
    github.py         Track B  (TBD)           PyGithub: branches, PRs, Actions
    docker.py         Track B  (TBD)           image build/tag/run, container state
    prometheus.py     Track C  (TBD)           alert + metric + log queries

Naming: ``<system>_client.py``. One adapter per external system, one owner per
file, so no two people ever open the same file.

Two rules that keep this folder conflict-free:

1. **Never add code here that is not a thin adapter.** No orchestration, no
   business rules, no agent logic.
2. **This ``__init__.py`` stays import-free.** Do not re-export adapters from
   it; import the module you need directly
   (``from integrations.jira_client import JiraAdapter``). Otherwise every
   adapter addition becomes a three-way merge on this file.

The OpenRouter wrapper is **not** here — it lives in ``shared/llm_client.py``
because every track needs it and it must stay a single shared implementation.
"""

from __future__ import annotations

__all__: list[str] = []
