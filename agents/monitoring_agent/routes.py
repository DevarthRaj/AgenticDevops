"""Integration routes for the Monitoring Agent with the AgentOps orchestrator.

This module ties the :class:`MonitoringAgent` into the LangGraph workflow,
providing the ``monitor`` callback that the orchestrator's ``_monitor`` node
invocates after the deployment stage.

Typical usage in the orchestrator setup:

    from agents.monitoring_agent import MonitoringAgent
    from agents.monitoring_agent.routes import build_monitor_callback

    monitoring = MonitoringAgent(memory=shared_memory_client, jira=jira_adapter)
    monitor_callback = build_monitor_callback(monitoring)
    workflow = Workflow(..., monitor=monitor_callback)
"""

from __future__ import annotations

from typing import Any, Optional

from shared.config import Settings, get_settings
from shared.memory import SharedMemoryClient
from shared.schemas import IncidentReport
from orchestrator.graph import validate_state

from .monitor import MonitoringAgent


def build_monitor_callback(
    monitoring_agent: MonitoringAgent,
) -> Any:
    """Build the ``monitor`` callback injected into the orchestrator ``Workflow``.

    The returned callable matches the signature expected by
    :class:`orchestrator.graph.Workflow._monitor`:

        callback(state: AgentOpsState) -> IncidentReport | None

    Args:
        monitoring_agent: The :class:`MonitoringAgent` instance that will perform
            the actual Prometheus/log checks and incident reporting.

    Returns:
        A callable that the orchestrator can pass as the ``monitor`` parameter.
    """

    def _monitor_callback(state: dict) -> Optional[IncidentReport]:
        validated = validate_state(state)
        return monitoring_agent.monitor_callback(validated)

    return _monitor_callback


def integrate_into_workflow(
    workflow: Any,
    *,
    monitoring_agent: MonitoringAgent,
    jira: Optional[Any] = None,
) -> Any:
    """Wire a :class:`MonitoringAgent` into an existing :class:`orchestrator.graph.Workflow`.

    This replaces the workflow's ``monitor`` attribute with a callback derived from
    the supplied agent, and also injects the Jira adapter if provided so that the
    monitoring agent can create Jira incidents automatically.

    Args:
        workflow: The :class:`orchestrator.graph.Workflow` instance to modify.
        monitoring_agent: The monitoring agent whose callback will be used.
        jira: Optional :class:`integrations.jira_client.JiraAdapter` for automatic
            Jira incident creation.

    Returns:
        The same workflow instance with the monitor callback wired in.
    """
    workflow.monitor = build_monitor_callback(monitoring_agent)
    if jira is not None:
        monitoring_agent.jira = jira
    return workflow