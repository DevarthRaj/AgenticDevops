"""FastAPI routes for standalone Track A workflows and human decisions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from orchestrator.graph import Workflow

_PAGE = Path(__file__).with_name("dashboard.html")


class Submission(BaseModel):
    requirement: str = Field(min_length=1)
    source_type: str = "feature"


class Review(BaseModel):
    pending_id: str
    approved: bool | None = None
    comments: str = ""
    answer: str | None = None


def create_app(workflow: Workflow | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = workflow if workflow is not None else Workflow()
        app.state.workflow = service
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

    @app.get("/api/runs")
    def list_runs(request: Request) -> list[dict]:
        return request.app.state.workflow.list()

    @app.post("/api/runs", status_code=201)
    def submit(body: Submission, request: Request) -> dict:
        try:
            return request.app.state.workflow.start(body.requirement, body.source_type)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, request: Request) -> dict:
        try:
            return request.app.state.workflow.get(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc

    @app.post("/api/runs/{run_id}/review")
    def review(run_id: str, body: Review, request: Request) -> dict:
        try:
            return request.app.state.workflow.resume(
                run_id, body.pending_id, body.model_dump(exclude={"pending_id"})
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
