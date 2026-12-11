from agents.monitoring_agent import MonitoringAgent
from shared.config import Settings
from shared.memory import SharedMemoryClient


def test_monitoring_agent_uses_run_context_and_reports_incidents():
    memory = SharedMemoryClient(settings=Settings(_env_file=None, agentops_mode="standalone"))
    try:
        memory.set_context("run", "monitoring_agent", "service_name", {"service_name": "checkout"})
        agent = MonitoringAgent(memory)
        assert agent.check_logs("run", "checkout", [{"level": "info", "message": "OK"}]) is None
        report = agent.check_logs("run", "checkout", [{"level": "error", "message": "Timeout"}])
        assert report.metric_log_evidence == "Timeout"
        assert agent.monitor_callback({"thread_id": "run"}).service_name == "checkout"
    finally:
        memory.close()
