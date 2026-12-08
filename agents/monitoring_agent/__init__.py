"""Monitoring Agent for Track C: Prometheus/Grafana anomaly detection and incident reporting.

The Monitoring Agent observes deployed services, detects anomalies via Prometheus queries
and log analysis, and reports incidents back into the AgentOps orchestrator so that
the HITL workflow can pause and request human sign-off.

Typical usage:

    from agents.monitoring_agent import MonitoringAgent
    agent = MonitoringAgent(memory=shared_memory_client, jira=jira_adapter)
    incident = agent.check_anomalies(run_id, service_name)
    if incident:
        agent.report_incident(incident)
"""

from __future__ import annotations

from typing import Any, Optional

from shared.memory import SharedMemoryClient, StreamEvent, StreamEventType
from shared.schemas import IncidentReport, RiskLevel

__all__ = ["MonitoringAgent", "StreamEvent", "StreamEventType"]