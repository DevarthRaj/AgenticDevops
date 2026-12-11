#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [[ -x .venv/Scripts/python.exe ]]; then
  python=.venv/Scripts/python.exe
elif [[ -x .venv/bin/python ]]; then
  python=.venv/bin/python
else
  echo "Set up the project's .venv before running this script." >&2
  exit 1
fi

export AGENTOPS_MODE=standalone
if [[ "${1:-run}" == run && "${2:-}" == --live ]]; then
  export AGENTOPS_LIVE_PLANNING=1
fi

tests=(
  tests/test_shared.py
  tests/test_jira_client.py
  tests/test_shared_memory.py
  tests/test_orchestrator_persistence.py
  tests/test_plan_agent.py
  tests/test_plan_review_jira.py
  tests/test_orchestrator_graph.py
  tests/test_hitl_dashboard.py
)

case "${1:-run}" in
  run|test)
    "$python" -m ruff check shared integrations/jira_client.py \
      agents/plan_agent orchestrator hitl_dashboard "${tests[@]}"
    "$python" -m pytest -q "${tests[@]}"
    if [[ "${1:-run}" == run ]]; then
      exec "$python" -m uvicorn hitl_dashboard.app:app \
        --host 127.0.0.1 --port 8000
    fi
    ;;
  api)
    echo "Track A service status (credential values hidden):"
    curl --fail --silent --show-error http://127.0.0.1:8000/api/status
    printf '\n'
    curl --fail --silent --show-error http://127.0.0.1:8000/api/runs
    printf '\n'
    curl --fail --silent --show-error \
      -H 'Content-Type: application/json' \
      --data '{"requirement":"Add a readiness endpoint","source_type":"feature"}' \
      http://127.0.0.1:8000/api/runs
    printf '\n'
    ;;
  *)
    echo "Usage: bash run-track-a.sh [run [--live]|test|api]" >&2
    exit 2
    ;;
esac
