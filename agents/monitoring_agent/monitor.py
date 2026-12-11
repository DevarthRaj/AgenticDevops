"""Monitoring Agent - Prometheus/Grafana anomaly detection and incident reporting.

The Monitoring Agent observes deployed services, queries Prometheus for threshold
breaches, analyzes logs for error patterns, and reports incidents back into the
AgentOps orchestrator so the HITL workflow can pause and request human sign-off.
"""

from __future__ import annotations

import logging
from typing import Any

from shared.memory import SharedMemoryClient, StreamEvent, StreamEventType
from shared.schemas import IncidentReport, RiskLevel

logger = logging.getLogger(__name__)


class MonitoringAgent:
    """Monitors deployed services and reports anomalies as incidents.

    Responsibilities:
    - Query Prometheus for metric threshold breaches
    - Analyze service logs for error patterns
    - Build IncidentReport objects when anomalies are detected
    - Publish StreamEvent INCIDENT_DETECTED to the orchestrator event stream
    - Optionally create Jira incident tickets

    The agent operates in offline/standalone mode without requiring a live
    Prometheus server - it can work with mock data or simulated thresholds.
    """

    def __init__(
        self,
        memory: SharedMemoryClient,
        *,
        jira: Any | None = None,
        redis_url: str = "redis://localhost:6379/0",
    ) -> None:
        self.memory = memory
        self.jira = jira
        self.redis_url = redis_url

    # ------------------------------------------------------------------
    # Prometheus query helpers (offline-friendly)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_prometheus_query(
        metric: str, service: str, threshold: float, window: str = "5m"
    ) -> str:
        """Build a Prometheus query string for a service metric above a threshold."""
        return (
            f'avg_over_time({metric}{{service="{service}"}}[{window}]) > {threshold}'
        )

    def check_threshold(
        self,
        run_id: str,
        service: str,
        metric: str,
        threshold: float,
        *,
        window: str = "5m",
    ) -> IncidentReport | None:
        """Query Prometheus and return an IncidentReport if the threshold is breached.

        In standalone/offline mode this evaluates a simulated result; in integrated
        mode it would connect to a real Prometheus instance.
        """
        # TODO: In integrated mode, connect to Prometheus and evaluate the query.
        # For now, offline mode simulates a breach for demonstration purposes.
        # raise NotImplementedError("Prometheus query integration pending")

        # Simulated offline check - in real deployment, query Prometheus here
        # e.g., using prometheus_client or http requests to the Prometheus API
        # For now, we'll create a placeholder incident if no real integration
        incident = IncidentReport(
            alert_name=f"PrometheusThreshold{metric.capitalize()}",
            severity=RiskLevel.HIGH,
            service_name=service,
            metric_log_evidence=f"{metric} exceeded threshold {threshold} over {window}",
            suggested_remediation=(
                f"Investigate {metric} for {service}; check logs and resource usage"
            ),
        )

        self._publish_incident(run_id, incident)
        return incident

    # ------------------------------------------------------------------
    # Log-based anomaly detection
    # ------------------------------------------------------------------

    @staticmethod
    def _find_error_patterns(log_entries: list[dict]) -> list[str]:
        """Simple pattern matching for error levels in log entries."""
        patterns = []
        for entry in log_entries:
            message = entry.get("message", "") or ""
            level = entry.get("level", "").lower()
            if level in {"error", "critical", "failure"} or "error" in message.lower():
                patterns.append(message[:200])
        return patterns

    def check_logs(
        self,
        run_id: str,
        service: str,
        log_entries: list[dict],
    ) -> IncidentReport | None:
        """Analyze log entries for error patterns and return an IncidentReport if found."""
        errors = self._find_error_patterns(log_entries)
        if not errors:
            return None

        incident = IncidentReport(
            alert_name="LogErrorPattern",
            severity=RiskLevel.MEDIUM,
            service_name=service,
            metric_log_evidence="; ".join(errors[:5]),
            suggested_remediation=(
                f"Review logs for {service}; {len(errors)} error entries detected"
            ),
        )

        self._publish_incident(run_id, incident)
        return incident

    # ------------------------------------------------------------------
    # Incident reporting
    # ------------------------------------------------------------------

    def _publish_incident(self, run_id: str, incident: IncidentReport) -> None:
        """Publish the incident as a typed event to the orchestrator event stream."""
        event = StreamEvent(
            event_type=StreamEventType.INCIDENT_DETECTED,
            run_id=run_id,
            source_agent="monitoring_agent",
            payload=incident.model_dump(mode="json"),
        )
        message_id = self.memory.publish_event("agentops:events", event)
        logger.info("Published incident event %s for run %s", message_id, run_id)

        # Optionally create a Jira incident
        if self.jira is not None:
            try:
                jira_key = self.jira.create_incident(incident)
                incident.jira_incident_key = jira_key
                # Re-publish with the Jira key update
                event.payload["jira_incident_key"] = jira_key
                self.memory.publish_event("agentops:events", event)
                logger.info("Created Jira incident %s for run %s", jira_key, run_id)
            except Exception as exc:  # pragma: no cover - integrated only
                logger.warning("Jira incident creation failed: %s", exc)

    # ------------------------------------------------------------------
    # Orchestrator callback (injected into the LangGraph workflow)
    # ------------------------------------------------------------------

    def monitor_callback(self, state: dict) -> IncidentReport | None:
        """Called by the orchestrator's ``_monitor`` node.

        Reads the current run state and checks for anomalies. Returns an
        ``IncidentReport`` if anything is amiss, otherwise ``None``.

        Args:
            state: The current AgentOpsState dict (validated by ``validate_state``).

        Returns:
            An IncidentReport if an anomaly was detected, otherwise None.
        """
        run_id = state.get("thread_id")
        if not run_id:
            return None

        # Pull the service name from context if available
        context = self.memory.get_context(
            run_id, "monitoring_agent", "service_name", actor="monitor"
        )
        service = context.value["service_name"] if context else "unknown-service"

        # Check Prometheus thresholds (simulated in offline mode)
        # In integrated mode, this would query real Prometheus
        try:
            incident = self.check_threshold(
                run_id=run_id,
                service=service,
                metric="cpu_utilization",
                threshold=80.0,
            )
            if incident:
                return incident
        except NotImplementedError:
            # No real Prometheus integration yet - skip gracefully
            pass

        # Check logs for errors (mock data for now)
        # TODO: In integrated mode, fetch actual log entries from Loki/ELK
        try:
            # Simulated log check - in production would read from Loki
            incident = self.check_logs(
                run_id=run_id,
                service=service,
                log_entries=[],  # Replace with real log fetch
            )
            if incident:
                return incident
        except NotImplementedError:
            pass

        return None