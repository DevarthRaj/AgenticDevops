"""Monitoring Agent for Track C: Prometheus/Grafana anomaly detection and incident reporting.

The Monitoring Agent observes deployed services, detects anomalies via Prometheus queries
and log analysis, and reports incidents back into the AgentOps orchestrator so that
the HITL workflow can pause and request human sign-off.

Typical usage:

    from agents.monitoring_agent import MonitoringAgent
    agent = MonitoringAgent(memory=shared_memory_client, jira=jira_adapter)
    incident = agent.check_logs(run_id, service_name, log_entries)
"""

from __future__ import annotations

from shared.memory import StreamEvent, StreamEventType

from .monitor import MonitoringAgent

__all__ = ["MonitoringAgent", "StreamEvent", "StreamEventType"]