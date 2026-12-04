import csv
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypeVar

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, ValidationError

from .alerts import AlertReceiptReader
from .domain import AnalysisRunner, EventInput, MonitoringInput, Name
from .service import WorkbenchConflict, WorkbenchService

Response = TypeVar("Response")
logger = logging.getLogger(__name__)


class ImportRequest(BaseModel):
    format: Literal["json", "csv"]
    content: str = Field(min_length=1, max_length=8_000_000)
    authorized: Literal[True]


class ResearchRequest(BaseModel):
    request_id: Name


class ReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reason: Name


def _execute(operation: Callable[..., Response], *args: object) -> Response:
    try:
        return operation(*args)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkbenchConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValidationError as exc:
        detail = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors(include_input=False))
        raise HTTPException(status_code=422, detail=f"导入资料字段有误：{detail}") from exc
    except (ValueError, csv.Error) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _require(identity, *roles: str) -> None:
    if identity.role.lower() not in roles:
        raise HTTPException(status_code=403, detail="当前角色无权执行此操作")


def create_router(
    *, db_path: str | Path, fixture_path: str | Path, resolve_identity: Callable,
    run_analysis: AnalysisRunner | None = None,
    on_job_snapshot: Callable[[str, str, dict], None] | None = None,
    schedule_inline: bool = True,
    mysql_url: str | None = None,
    allow_fixture_imports: bool = True,
    alert_receipts: AlertReceiptReader | None = None,
) -> APIRouter:
    service = WorkbenchService(
        db_path=db_path, fixture_path=fixture_path, run_analysis=run_analysis, mysql_url=mysql_url,
    )
    router = APIRouter(prefix="/api/workbench", tags=["workbench"])

    def publish(workspace_id: str, job: dict) -> None:
        if on_job_snapshot is not None:
            try:
                on_job_snapshot(workspace_id, job["job_id"], job)
            except Exception:
                logger.exception("Could not publish workbench job snapshot (%s)", job["job_id"])

    def run_and_publish(workspace_id: str, job_id: str) -> None:
        service.run_job(workspace_id, job_id, on_started=lambda job: publish(workspace_id, job))
        publish(workspace_id, service.get_job(workspace_id, job_id))

    @router.post("/imports/fixture")
    def import_fixture(identity=Depends(resolve_identity)):
        _require(identity, "analyst", "reviewer", "admin")
        if not allow_fixture_imports:
            raise HTTPException(status_code=403, detail="当前部署已关闭演示样例导入")
        return _execute(service.import_fixture, identity.workspace_id, identity.user_id)

    @router.post("/imports")
    def import_text(payload: ImportRequest, identity=Depends(resolve_identity)):
        _require(identity, "analyst", "reviewer", "admin")
        return _execute(
            service.import_text, identity.workspace_id, identity.user_id, payload.format, payload.content,
        )

    @router.get("/documents")
    def list_documents(identity=Depends(resolve_identity)):
        return {"documents": service.list_documents(identity.workspace_id)}

    @router.post("/monitor/run")
    def run_monitor(payload: MonitoringInput, identity=Depends(resolve_identity)):
        _require(identity, "analyst", "reviewer", "admin")
        return _execute(service.run_monitor, identity.workspace_id, identity.user_id, payload)

    @router.post("/events")
    def create_event(payload: EventInput, identity=Depends(resolve_identity)):
        _require(identity, "analyst", "reviewer", "admin")
        return _execute(service.create_event, identity.workspace_id, identity.user_id, payload)

    @router.get("/events")
    def list_events(identity=Depends(resolve_identity)):
        return {"events": service.list_events(identity.workspace_id)}

    @router.get("/events/{event_id}")
    def get_event(event_id: str, identity=Depends(resolve_identity)):
        return _execute(service.get_event, identity.workspace_id, event_id)

    @router.post("/events/{event_id}/research", status_code=202)
    def submit_research(
        event_id: str, payload: ResearchRequest, background_tasks: BackgroundTasks,
        identity=Depends(resolve_identity),
    ):
        _require(identity, "analyst", "reviewer", "admin")
        job = _execute(service.enqueue_job, identity.workspace_id, identity.user_id, event_id, payload.request_id)
        publish(identity.workspace_id, job)
        if schedule_inline and job["status"] == "queued":
            background_tasks.add_task(run_and_publish, identity.workspace_id, job["job_id"])
        return job

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str, identity=Depends(resolve_identity)):
        return _execute(service.get_job, identity.workspace_id, job_id)

    @router.post("/jobs/{job_id}/run", status_code=202)
    def resume_job(job_id: str, background_tasks: BackgroundTasks, identity=Depends(resolve_identity)):
        _require(identity, "analyst", "reviewer", "admin")
        job = _execute(service.requeue_job, identity.workspace_id, job_id)
        publish(identity.workspace_id, job)
        if schedule_inline and job["status"] == "queued":
            background_tasks.add_task(run_and_publish, identity.workspace_id, job_id)
        return job

    @router.get("/reports/{report_id}")
    def get_report(report_id: str, identity=Depends(resolve_identity)):
        return _execute(service.get_report, identity.workspace_id, report_id)

    @router.post("/reports/{report_id}/review")
    def review_report(report_id: str, payload: ReviewRequest, identity=Depends(resolve_identity)):
        _require(identity, "reviewer", "admin")
        return _execute(
            service.review_report, identity.workspace_id, identity.user_id, report_id, payload.decision, payload.reason,
        )

    @router.get("/alerts")
    def list_alerts(identity=Depends(resolve_identity)):
        alerts = service.list_alerts(identity.workspace_id)
        if alert_receipts is not None:
            alert_receipts.apply(identity.workspace_id, alerts)
        return {"alerts": alerts}

    return router
