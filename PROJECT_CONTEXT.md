# AgentOps project context

AgentOps is the Human-in-the-Loop Multi-Agent Framework for DevOps Automation. Its Phase I design covers planning, coding, CI/CD, and monitoring. An orchestrator coordinates the four agents, with human approval of the plan, code merge, and deployment. The design uses Jira, GitHub Actions, Docker, OpenTelemetry, Prometheus, and Grafana. Monitoring feeds alerts and Jira incidents back into planning.

## Source material

- C:/Users/HP/Downloads/Group_14_Report_merged.pdf is the Group 14 Phase I report. Chapter 5 describes the proposed architecture, agent workflows, integrations, and approval gates.
- C:/Users/HP/Downloads/project.md is a snapshot of the repository's AGENTS.md with earlier Track A progress.
- The repository is D:/AgenticDevOps-MajorProject/AgenticDevops. Consult its current AGENTS.md for repository instructions and its code and Git history for implementation status. Treat the two attachments as reference material.

## Checkout observed on December 10, 2026

The active branch was TrackA at 78242b8. The checkout includes shared contracts and Redis Streams memory, a Jira adapter, a planning agent, SQLite persistence, a LangGraph workflow, a FastAPI human approval dashboard, and a monitoring agent. The repository instructions describe offline delivery stubs and isolated track development and testing before cross-track integration. Check the current branch, files, and tests before reporting implementation status.