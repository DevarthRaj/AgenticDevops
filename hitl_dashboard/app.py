"""FastAPI routes for standalone Track A workflows and human decisions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from configparser import ConfigParser
from contextlib import asynccontextmanager
from os import getenv
from pathlib import Path
from threading import Event, Thread
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from agents.plan_agent import PlanAgent
from integrations.jira_client import JiraAdapter
from orchestrator.graph import StandaloneDelivery, Workflow
from orchestrator.persistence import reject_secrets
from shared.config import DEFAULT_OPENROUTER_API_KEY, Settings, get_settings
from shared.llm_client import LLMError, OpenRouterClient

from .test_runs import CHECKS, UNAVAILABLE, DashboardChecks

load_dotenv()

_PAGE = Path(__file__).with_name("dashboard.html")
_REPO_ROOT = _PAGE.parent.parent


class Submission(BaseModel):
    requirement: str = Field(min_length=1)
    source_type: str = "feature"
    repo_url: str = ""
    dry_run: bool | None = None


class TestSelection(BaseModel):
    scope: Literal["a", "b", "c", "integrated"]
    mode: Literal["quality", "live"]


class Review(BaseModel):
    pending_id: str
    approved: bool | None = None
    comments: str = ""
    answer: str | None = None


def service_status(service: Workflow | None = None) -> dict:
    settings = service.settings if service is not None else get_settings()
    planner = service.planner if service is not None else None
    jira = getattr(planner, "jira", None)
    openrouter_ready = settings.openrouter_api_key.strip() not in {
        "", DEFAULT_OPENROUTER_API_KEY,
    }
    openrouter_live = (
        getattr(planner, "llm", None) is not None
        or (openrouter_ready and settings.agentops_live_planning)
    )
    github_mode = "live" if settings.github_token.strip() else "dry-run"
    docker_mode = "live" if settings.docker_deploy_enabled else "simulated"
    return {
        "OPENROUTER_API_KEY": "configured" if openrouter_ready else "missing or placeholder",
        "JIRA_API_TOKEN": "configured" if settings.jira_configured else "Jira settings incomplete",
        "OpenRouter": "live" if openrouter_live else "offline",
        "Jira": "live" if jira is not None and not jira.dry_run else "dry-run",
        "Memory": type(service.memory.backend).__name__ if service else "InMemoryBackend",
        "SQLite": "local",
        "GitHub": github_mode,
        "Deployment": docker_mode,
        "GitHub and deployment": (
            f"GitHub: {github_mode}, Deployment: {docker_mode}"
        ),
    }


def _track_config() -> ConfigParser:
    config = ConfigParser()
    config.read([_REPO_ROOT / "track-a.ini", _REPO_ROOT / "track-a.local.ini"], encoding="utf-8")
    return config


def _live_planning_enabled(config: ConfigParser, settings: Settings | None = None) -> bool:
    override = getenv("AGENTOPS_LIVE_PLANNING")
    if override is not None:
        return override.strip().lower() in {"1", "true", "yes"}
    if settings is not None and settings.agentops_live_planning:
        return True

    return config.getboolean("track_a", "live_planning", fallback=False)


def _build_workflow() -> Workflow:
    config = _track_config()
    settings = get_settings().model_copy(update={
        "redis_enabled": config.getboolean("track_a", "redis_memory", fallback=False),
    })
    if not _live_planning_enabled(config, settings):
        return Workflow(settings=settings)
    if (
        settings.openrouter_api_key.strip() in {"", DEFAULT_OPENROUTER_API_KEY}
        or not settings.jira_configured
    ):
        raise RuntimeError("Live planning requires OpenRouter and Jira settings in .env")

    workflow = Workflow(settings=settings)
    llm_client = OpenRouterClient(settings=settings)
    workflow.planner = PlanAgent(
        settings=settings,
        llm=llm_client,
        jira=JiraAdapter(settings=settings, epic_link_field="parent"),
        memory=workflow.memory,
    )
    coder_cls_attr = getattr(type(workflow.coder), "llm", None)
    if (isinstance(coder_cls_attr, property) and coder_cls_attr.fset is not None) or (
        coder_cls_attr is None and "llm" in getattr(workflow.coder, "__dict__", {})
    ):
        workflow.coder.llm = llm_client
    return workflow


def create_app(workflow: Workflow | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = workflow if workflow is not None else _build_workflow()
        app.state.workflow = service
        app.state.test_runs = DashboardChecks(get_settings())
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

    @app.get("/dashboard/console.js", include_in_schema=False)
    def console_script() -> FileResponse:
        return FileResponse(_PAGE.with_name("console.js"), media_type="text/javascript")

    @app.get("/api/status")
    def status(request: Request) -> dict:
        return service_status(request.app.state.workflow)


    @app.get("/api/operations")
    def operations(request: Request) -> dict:
        service = request.app.state.workflow
        llm = getattr(service.planner, "llm", None)
        services = service_status(service)
        redis_requested = service.settings.redis_enabled or not service.settings.is_standalone
        services["Redis"] = (
            "Selected" if services["Memory"] == "RedisMemoryBackend"
            else "Unavailable at startup. Check REDIS_URL and restart the dashboard."
            if redis_requested else "Disabled. Set redis_memory in track-a.local.ini."
        )
        services["SQLite path"] = service.settings.sqlite_db_path
        return {
            "services": services,
            "agents": {
                "plan": ["Wired", "Live LLM and Jira are selected independently of delivery."
                         if llm is not None else "Local planning with Jira dry run."],
                "code": ["Simulated", "Standalone delivery supplies a demo change."]
                if isinstance(service.coder, StandaloneDelivery)
                else ["Wired", type(service.coder).__name__],
                "cicd": ["Simulated", "Validation and deployment use standalone delivery."]
                if isinstance(service.cicd, StandaloneDelivery)
                else ["Wired", type(service.cicd).__name__],
                "monitor": ["Unwired", "The workflow has no telemetry callback."]
                if service.monitor is None else ["Wired", "Monitoring callback attached."],
            },
            "test_targets": [
                {"scope": scope, "mode": mode, "reason": UNAVAILABLE.get((scope, mode))}
                for scope in ("a", "b", "c", "integrated") for mode in ("quality", "live")
            ],
            "test_config": CHECKS,
            "test": request.app.state.test_runs.snapshot(),
        }

    @app.get("/memory", response_class=HTMLResponse)
    @app.get("/logs", response_class=HTMLResponse)
    def inspection_page(request: Request) -> str:
        page = _PAGE.with_name("inspection.html").read_text(encoding="utf-8")
        return page.replace("__VIEW__", "memory" if request.url.path == "/memory" else "logs")

    @app.get("/dashboard/inspection.js", include_in_schema=False)
    def inspection_script() -> FileResponse:
        return FileResponse(_PAGE.with_name("inspection.js"), media_type="text/javascript")

    @app.get("/api/memory")
    def inspect_memory(request: Request) -> dict:
        service = request.app.state.workflow
        records = service.memory.inspect_context()
        entries = []
        for entry in records[:250]:
            record = entry.model_dump(mode="json")
            try:
                reject_secrets(record["value"])
            except ValueError:
                record["value"] = {"message": "Credential data withheld."}
            entries.append(record)
        return {
            "backend": type(service.memory.backend).__name__,
            "total": len(records),
            "entries": entries,
            **service.memory.access_snapshot(),
        }

    @app.get("/api/agent-logs")
    def agent_logs(request: Request) -> list[dict]:
        return request.app.state.workflow.activity.snapshot()

    @app.post("/api/test-runs", status_code=202)
    def start_test(body: TestSelection, request: Request) -> dict:
        if request.headers.get("x-agentops-dashboard") != "1":
            raise HTTPException(status_code=403, detail="Dashboard request header required.")
        try:
            request.app.state.test_runs.start(body.scope, body.mode)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"state": "accepted"}

    @app.post("/api/sqlite/clear")
    def clear_sqlite(request: Request) -> dict:
        if request.headers.get("x-agentops-dashboard") != "1":
            raise HTTPException(status_code=403, detail="Dashboard request header required.")
        try:
            request.app.state.workflow.clear_database()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"state": "cleared"}

    @app.get("/api/runs")
    def list_runs(request: Request) -> list[dict]:
        return request.app.state.workflow.list()

    @app.post("/api/runs", status_code=201)
    def submit(body: Submission, request: Request) -> dict:
        service = request.app.state.workflow
        has_github_token = bool(service.settings.github_token.strip())
        if body.dry_run is not None:
            dry_run = body.dry_run
        else:
            dry_run = service.settings.is_standalone and not has_github_token
        try:
            return service.start(
                body.requirement,
                body.source_type,
                repo_url=body.repo_url,
                dry_run=dry_run,
            )
        except LLMError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"OpenRouter error: {exc}",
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
                detail=f"OpenRouter error: {exc}",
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
                detail=f"OpenRouter error: {exc}",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
