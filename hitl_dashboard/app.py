"""FastAPI routes for standalone Track A workflows and human decisions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from configparser import ConfigParser
from contextlib import asynccontextmanager
from os import getenv
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from agents.plan_agent import PlanAgent
from integrations.jira_client import JiraAdapter
from orchestrator.graph import Workflow
from shared.config import DEFAULT_OPENROUTER_API_KEY, get_settings
from shared.llm_client import LLMError, OpenRouterClient

_PAGE = Path(__file__).with_name("dashboard.html")
_REPO_ROOT = _PAGE.parent.parent


class Submission(BaseModel):
    requirement: str = Field(min_length=1)
    source_type: str = "feature"


class Review(BaseModel):
    pending_id: str
    approved: bool | None = None
    comments: str = ""
    answer: str | None = None


def service_status(service: Workflow | None = None) -> dict:
    settings = get_settings()
    planner = service.planner if service is not None else None
    jira = getattr(planner, "jira", None)
    openrouter_ready = settings.openrouter_api_key.strip() not in {
        "", DEFAULT_OPENROUTER_API_KEY,
    }
    return {
        "OPENROUTER_API_KEY": "configured" if openrouter_ready else "missing or placeholder",
        "JIRA_API_TOKEN": "configured" if settings.jira_configured else "Jira settings incomplete",
        "OpenRouter": "live" if getattr(planner, "llm", None) is not None else "offline",
        "Jira": "live" if jira is not None and not jira.dry_run else "dry-run",
        "Memory": type(service.memory.backend).__name__ if service else "InMemoryBackend",
        "SQLite": "local",
        "GitHub and deployment": "simulated",
    }


def _live_planning_enabled() -> bool:
    override = getenv("AGENTOPS_LIVE_PLANNING")
    if override is not None:
        return override == "1"

    config = ConfigParser()
    config.read([_REPO_ROOT / "track-a.ini", _REPO_ROOT / "track-a.local.ini"], encoding="utf-8")
    return config.getboolean("track_a", "live_planning", fallback=False)


def _build_workflow() -> Workflow:
    if not _live_planning_enabled():
        return Workflow()

    settings = get_settings()
    status = service_status()
    if status["OPENROUTER_API_KEY"] != "configured" or not settings.jira_configured:
        raise RuntimeError("Live planning requires OpenRouter and Jira settings in .env")

    workflow = Workflow(settings=settings)
    workflow.planner = PlanAgent(
        settings=settings,
        llm=OpenRouterClient(settings=settings),
        jira=JiraAdapter(settings=settings, epic_link_field="parent"),
        memory=workflow.memory,
    )
    return workflow


def create_app(workflow: Workflow | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = workflow if workflow is not None else _build_workflow()
        app.state.workflow = service
        for name, status in service_status(service).items():
            print(f"{name}: {status}", flush=True)
        stop = Event()
        service.worker.restore_context()
        background = Thread(target=service.worker.run, args=(stop,), daemon=True)
        background.start()
        try:
            yield
        finally:
            stop.set()
            background.join()
            if workflow is None:
                service.close()

    app = FastAPI(title="AgentOps", lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return _PAGE.read_text(encoding="utf-8")

    @app.get("/api/status")
    def status(request: Request) -> dict:
        return service_status(request.app.state.workflow)

    @app.get("/api/runs")
    def list_runs(request: Request) -> list[dict]:
        return request.app.state.workflow.list()

    @app.post("/api/runs", status_code=201)
    def submit(body: Submission, request: Request) -> dict:
        try:
            return request.app.state.workflow.start(body.requirement, body.source_type)
        except LLMError as exc:
            raise HTTPException(
                status_code=502,
                detail="OpenRouter did not return a usable plan. Try again or change the model.",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, request: Request) -> dict:
        try:
            return request.app.state.workflow.get(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc

    @app.post("/api/runs/{run_id}/retry-planning")
    def retry_planning(run_id: str, request: Request) -> dict:
        try:
            return request.app.state.workflow.retry_planning(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except LLMError as exc:
            raise HTTPException(
                status_code=502,
                detail="OpenRouter still did not return a usable plan.",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/review")
    def review(run_id: str, body: Review, request: Request) -> dict:
        try:
            return request.app.state.workflow.resume(
                run_id, body.pending_id, body.model_dump(exclude={"pending_id"})
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except LLMError as exc:
            raise HTTPException(
                status_code=502,
                detail="OpenRouter did not return a usable plan. Try again or change the model.",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
