"""Authenticated workspace server for the Shangyu extension."""

import os
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from app.progress import ProgressBroker, create_progress_router
from app.report_chat.model_assist import ExcerptSelector
from app.report_chat.router import create_router as create_chat_router
from app.workbench.alerts import AlertReceiptReader
from app.workbench.core_bridge import LegacyResearchRunner
from app.workbench.lead_search import create_lead_search_router
from app.workbench.operations import create_operations_router
from app.workbench.pdf_artifacts import create_pdf_router
from app.workbench.router import create_router as create_workbench_router
from app.workbench.source_sync import create_source_router
from app.workbench.service import WorkbenchService
from app.workbench_db import Database
from app.workbench_identity import Identity, OIDCSettings, make_identity_dependency
from app.workbench_mcp import create_mcp
from app.workbench_ocr import create_ocr_router
from fastapi import Depends, FastAPI, HTTPException, Response

ROOT = Path(__file__).resolve().parent.parent


def create_app(
    *,
    state_dir: Path,
    fixture_path: Path,
    analyst_token: str,
    reviewer_token: str,
    redis_url: str | None = None,
    mysql_url: str | None = None,
    core_url: str | None = None,
    schedule_inline: bool = True,
    selector: ExcerptSelector | None = None,
    oidc: OIDCSettings | None = None,
    alert_receipts: AlertReceiptReader | None = None,
    tavily_key: str = "",
) -> FastAPI:
    db_path = state_dir / "workbench.sqlite3"
    resolve_identity = make_identity_dependency(analyst_token, reviewer_token, oidc=oidc)
    run_analysis = LegacyResearchRunner(core_url) if core_url else None
    service = WorkbenchService(db_path=db_path, fixture_path=fixture_path, mysql_url=mysql_url)
    broker = ProgressBroker(redis_url)
    mcp_server, mcp_app = create_mcp(service, resolve_identity)

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp_server.session_manager.run():
            try:
                yield
            finally:
                await broker.close()

    app = FastAPI(title="尚舆事件研判工作台", lifespan=lifespan)

    def read_job(job_id: str, workspace_id: str):
        try:
            return service.get_job(workspace_id, job_id)
        except LookupError:
            return None

    def load_report(report_id: str, workspace_id: str):
        try:
            report = service.get_report(workspace_id, report_id)
        except LookupError:
            return None
        return {
            "subject": report["subject"],
            "retrieved_on": report["window_end"],
            "report": report,
            "documents": report["evidence"],
        }

    def load_report_version(workspace_id: str, event_id: str, version: int):
        try:
            return service.get_report_version(workspace_id, event_id, version)
        except LookupError:
            return None

    def report_available(report_id: str, workspace_id: str) -> bool:
        return service.report_available(workspace_id, report_id)

    def emit_snapshot(workspace_id: str, job_id: str, snapshot: dict) -> None:
        anyio.from_thread.run(broker.publish, workspace_id, job_id, snapshot)

    app.include_router(create_workbench_router(
        db_path=db_path, fixture_path=fixture_path, resolve_identity=resolve_identity,
        on_job_snapshot=emit_snapshot, mysql_url=mysql_url,
        run_analysis=run_analysis, schedule_inline=schedule_inline,
        allow_fixture_imports=oidc is None, alert_receipts=alert_receipts,
    ))
    app.include_router(create_chat_router(
        db_path=db_path, fixture_path=fixture_path, resolve_identity=resolve_identity,
        load_report=load_report, load_report_version=load_report_version, report_available=report_available,
        mysql_url=mysql_url, selector=selector,
    ))
    app.include_router(create_progress_router(
        broker, read_job=read_job, actor_dependency=resolve_identity,
    ))
    app.include_router(create_operations_router(Database(db_path, mysql_url=mysql_url), broker, resolve_identity))
    app.include_router(create_ocr_router(resolve_identity))
    app.include_router(create_pdf_router(db_path=db_path, mysql_url=mysql_url, resolve_identity=resolve_identity))
    app.include_router(create_source_router(db_path=db_path, mysql_url=mysql_url, resolve_identity=resolve_identity))
    app.include_router(create_lead_search_router(resolve_identity, tavily_key))
    app.mount("/mcp", mcp_app)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/workbench/identity")
    def identity(actor: Identity = Depends(resolve_identity)) -> Identity:
        return actor

    @app.get("/api/workbench/reports/{report_id}/download")
    def download_report(report_id: str, actor: Identity = Depends(resolve_identity)):
        snapshot = load_report(report_id, actor.workspace_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        report = snapshot["report"]
        evidence = {item["evidence_id"]: item for item in report["evidence"]}
        sections = [
            "# 尚舆专题研判报告", "",
            f"**{report['subject']} · 第 {report['version']} 版**",
            f"时间范围 {report['window_start']} 至 {report['window_end']} · {report['status']}", "",
            "## 摘要", "", report["summary"], "",
            "## 有出处的发现", "",
        ]
        for finding in report["findings"]:
            sections.extend((f"- {finding['text']}", ""))
            for evidence_id in finding["evidence_ids"]:
                source = evidence[evidence_id]
                sections.append(
                    f"  - {source['source_record_id']} · {source['published_at']} · <{source['source_url']}>"
                )
        sections.extend(("", "## 研判", "", report["verdict"]))
        return Response(
            "\n".join(sections) + "\n",
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="report-v{report["version"]}.md"'},
        )

    return app


def _configured_receipts() -> AlertReceiptReader | None:
    path = os.getenv("SHANGYU_ALERT_RECEIPTS_PATH")
    if not path:
        return None
    channel = os.getenv("SHANGYU_ALERT_RECEIPTS_CHANNEL", "local_inbox")
    if channel == "local_inbox":
        return AlertReceiptReader(path, channel=channel, topic=os.getenv("SHANGYU_KAFKA_TOPIC"))
    if channel == "webhook":
        workspace_id = os.getenv("SHANGYU_ALERT_WEBHOOK_WORKSPACE_ID")
        recipient = os.getenv("SHANGYU_ALERT_WEBHOOK_RECIPIENT")
        if workspace_id and recipient:
            return AlertReceiptReader(path, channel=channel, workspace_id=workspace_id, recipient=recipient)
        return None
    raise ValueError("Invalid SHANGYU_ALERT_RECEIPTS_CHANNEL")


app = create_app(
    state_dir=Path(os.getenv("SHANGYU_STATE_DIR", ROOT / "var/workbench")),
    fixture_path=Path(os.getenv("SHANGYU_FIXTURE_PATH", ROOT / "data/cpsc_powerbank_seed.json")),
    analyst_token=os.getenv("SHANGYU_ANALYST_TOKEN", ""),
    reviewer_token=os.getenv("SHANGYU_REVIEWER_TOKEN", ""),
    redis_url=os.getenv("SHANGYU_REDIS_URL"),
    mysql_url=os.getenv("SHANGYU_MYSQL_URL"),
    core_url=os.getenv("SHANGYU_CORE_URL"),
    schedule_inline=(os.getenv("SHANGYU_WORKER_MODE", "inline") != "standalone" and os.getenv("SHANGYU_EXTERNAL_WORKER") != "1"),
    oidc=OIDCSettings.from_environment(os.environ),
    alert_receipts=_configured_receipts(),
    tavily_key=os.getenv("SHANGYU_TAVILY_API_KEY", ""),
    selector=(
        ExcerptSelector(
            os.environ["SHANGYU_QA_MODEL_URL"], os.environ["SHANGYU_QA_MODEL_NAME"],
            os.getenv("SHANGYU_QA_MODEL_KEY", ""),
        )
        if os.getenv("SHANGYU_QA_MODEL_URL") and os.getenv("SHANGYU_QA_MODEL_NAME") else None
    ),
)
