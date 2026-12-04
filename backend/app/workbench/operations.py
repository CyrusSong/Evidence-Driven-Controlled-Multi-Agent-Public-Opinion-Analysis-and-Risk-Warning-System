"""Dependency readiness and workspace-scoped operational counts."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.progress import ProgressBroker
from app.workbench_db import Database


def create_operations_router(database: Database, broker: ProgressBroker, identity: Callable) -> APIRouter:
    router = APIRouter(tags=["operations"])

    def database_ready() -> bool:
        try:
            with database.connection() as connection:
                connection.execute("SELECT job_id FROM wb_jobs LIMIT 1")
        except Exception:
            return False
        return True

    @router.get("/ready")
    async def ready() -> JSONResponse:
        available = await run_in_threadpool(database_ready)
        progress = await broker.health()
        return JSONResponse(
            {
                "status": ("degraded" if progress == "unavailable" else "ok") if available else "unavailable",
                "database": "ok" if available else "unavailable",
                "progress": progress,
            },
            status_code=200 if available else 503,
        )

    @router.get("/api/workbench/operations")
    def workspace_operations(actor=Depends(identity)) -> dict:
        try:
            with database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT j.status, COUNT(*) AS total, MIN(j.created_at) AS oldest,
                           SUM(CASE WHEN j.lease_until <= ? THEN 1 ELSE 0 END) AS expired
                    FROM wb_jobs j JOIN wb_events e ON j.event_id=e.event_id
                    WHERE e.workspace_id=? GROUP BY j.status
                    """,
                    (time(), actor.workspace_id),
                ).fetchall()
                outbox = connection.execute(
                    """
                    SELECT a.status, COUNT(*) AS total,
                           SUM(CASE WHEN p.attempts > 1 THEN 1 ELSE 0 END) AS retried
                    FROM wb_alerts a JOIN wb_reports r ON r.report_id=a.report_id
                    JOIN wb_events e ON r.event_id=e.event_id
                    LEFT JOIN wb_alert_publication p ON p.alert_id=a.alert_id
                    WHERE e.workspace_id=? GROUP BY a.status
                    """,
                    (actor.workspace_id,),
                ).fetchall()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="运行状态数据库暂不可用") from exc

        queued = next((row for row in rows if row["status"] == "queued"), None)
        running = next((row for row in rows if row["status"] == "running"), None)
        oldest_seconds = None
        if queued:
            oldest_seconds = max(0.0, (datetime.now(UTC) - datetime.fromisoformat(queued["oldest"])).total_seconds())
        jobs = dict.fromkeys(("queued", "running", "completed", "failed"), 0)
        jobs.update({row["status"]: row["total"] for row in rows})
        alerts = dict.fromkeys(("pending", "published", "failed"), 0)
        alerts.update({row["status"]: row["total"] for row in outbox})
        return {
            "jobs": jobs,
            "oldest_queued_seconds": oldest_seconds,
            "expired_running_leases": int(running["expired"]) if running else 0,
            "outbox": alerts,
            "retried_outbox_records": sum(int(row["retried"]) for row in outbox),
        }

    return router
