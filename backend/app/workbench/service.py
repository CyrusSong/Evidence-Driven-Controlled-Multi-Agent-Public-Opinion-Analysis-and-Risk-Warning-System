from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from app.workbench_db import WORKBENCH_MYSQL_SCHEMA, Database

from .alerts import MYSQL_PUBLICATION_SCHEMA, SQLITE_PUBLICATION_SCHEMA, publication_time
from .domain import (
    MAX_SNAPSHOT_ROWS,
    AnalysisInput,
    AnalysisRunner,
    Document,
    DocumentInput,
    EventInput,
    MonitoringInput,
    PublicationWindow,
    content_key,
    document_themes,
    fingerprint,
    fixture_documents,
    is_verified_notice,
    json_text,
    matches,
    normalize,
    offline_analysis,
    parse_import,
    risk_for,
    theme_key,
)

logger = logging.getLogger(__name__)


def _project_evidence(document: dict) -> dict:
    return {**document, "official_notice_verified": is_verified_notice(document)}


SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_documents (
    evidence_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, source_type TEXT NOT NULL,
    source_record_id TEXT NOT NULL, published_at TEXT NOT NULL, content_key TEXT NOT NULL,
    document TEXT NOT NULL, imported_at TEXT NOT NULL, imported_by TEXT NOT NULL,
    UNIQUE(workspace_id, source_type, source_record_id), UNIQUE(workspace_id, content_key)
);
CREATE INDEX IF NOT EXISTS wb_documents_window ON wb_documents(workspace_id, published_at);
CREATE TABLE IF NOT EXISTS wb_events (
    event_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, event_key TEXT NOT NULL,
    subject TEXT NOT NULL, theme TEXT NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
    created_at TEXT NOT NULL, created_by TEXT NOT NULL, UNIQUE(workspace_id, event_key)
);
CREATE TABLE IF NOT EXISTS wb_jobs (
    job_id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES wb_events(event_id),
    request_id TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
    snapshot_id TEXT NOT NULL, evidence TEXT NOT NULL, created_at TEXT NOT NULL,
    created_by TEXT NOT NULL, lease_token TEXT, lease_until REAL, error TEXT, report_id TEXT,
    UNIQUE(event_id, request_id), UNIQUE(event_id, version)
);
CREATE TABLE IF NOT EXISTS wb_reports (
    report_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE REFERENCES wb_jobs(job_id),
    event_id TEXT NOT NULL REFERENCES wb_events(event_id), version INTEGER NOT NULL,
    status TEXT NOT NULL, analysis TEXT NOT NULL, risk TEXT NOT NULL, created_at TEXT NOT NULL,
    reviewed_by TEXT, reviewed_at TEXT, review_reason TEXT, UNIQUE(event_id, version)
);
CREATE TABLE IF NOT EXISTS wb_alerts (
    alert_id TEXT PRIMARY KEY, report_id TEXT NOT NULL UNIQUE REFERENCES wb_reports(report_id),
    status TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL
);
"""


class WorkbenchConflict(ValueError):
    """The current business state does not permit this operation."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _publication_window(scope: PublicationWindow) -> tuple[str, str]:
    if scope.window_start > scope.window_end:
        raise ValueError("开始日期应早于或等于结束日期")
    return scope.window_start.isoformat(), scope.window_end.isoformat()


class WorkbenchService:
    def __init__(
        self, *, db_path: str | Path, fixture_path: str | Path,
        run_analysis: AnalysisRunner | None = None, mysql_url: str | None = None,
    ) -> None:
        self._fixture_path = Path(fixture_path)
        self._run_analysis = run_analysis or offline_analysis
        self._database = Database(db_path, mysql_url=mysql_url)
        self._database.initialize(SCHEMA + SQLITE_PUBLICATION_SCHEMA, WORKBENCH_MYSQL_SCHEMA + MYSQL_PUBLICATION_SCHEMA)
        self._connection = self._database.connection
        self._write_lock = " FOR UPDATE" if self._database.is_mysql else ""

    def _dedupe_sql(self, primary_key: str) -> str:
        if self._database.is_mysql:
            return f" ON DUPLICATE KEY UPDATE {primary_key}={primary_key}"
        return " ON CONFLICT DO NOTHING"

    def import_fixture(self, workspace_id: str, user_id: str) -> dict:
        docs = fixture_documents(self._fixture_path.read_text(encoding="utf-8"))
        return self._import_documents(workspace_id, user_id, docs, origin="fixture")

    def import_text(self, workspace_id: str, user_id: str, format_name: str, content: str) -> dict:
        docs = parse_import(format_name, content)
        return self._import_documents(workspace_id, user_id, docs, origin="import")

    def _import_documents(
        self, workspace_id: str, user_id: str, documents: list[DocumentInput], *, origin: str,
    ) -> dict:
        inserted = 0
        with self._connection(write=True) as conn:
            for doc in documents:
                evidence_id = uuid4().hex
                payload = Document(
                    **doc.model_dump(), evidence_id=evidence_id, origin=origin,
                ).model_dump(mode="json")
                result = conn.execute(
                    """
                    INSERT INTO wb_documents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """ + self._dedupe_sql("evidence_id"),
                    (
                        evidence_id, workspace_id, doc.source_type, doc.source_record_id,
                        doc.published_at.isoformat(), content_key(doc, origin=origin), json_text(payload), _now(), user_id,
                    ),
                )
                inserted += result.rowcount
        return {"inserted": inserted, "duplicates": len(documents) - inserted}

    def store_synced_document(self, conn, workspace_id: str, document: Document) -> str:
        provenance = document.provenance
        if document.origin != "sync" or provenance is None:
            raise ValueError("Synced evidence requires registry provenance")
        key = (workspace_id, document.source_type, document.source_record_id)
        current = conn.execute(
            """
            SELECT evidence_id, document FROM wb_documents
            WHERE workspace_id=? AND source_type=? AND source_record_id=?
            """ + self._write_lock,
            key,
        ).fetchone()
        digest = content_key(document, origin="sync")
        payload = json_text(document.model_dump(mode="json"))
        if current is not None:
            before = Document.model_validate_json(current["document"])
            if before.origin == "fixture" or (
                before.provenance and before.provenance.source_key != provenance.source_key
            ):
                raise WorkbenchConflict("Record identifier belongs to another registered source")
            conn.execute(
                """
                UPDATE wb_documents SET evidence_id=?, published_at=?, content_key=?, document=?,
                    imported_at=?, imported_by=?
                WHERE workspace_id=? AND source_type=? AND source_record_id=?
                """,
                (
                    document.evidence_id, document.published_at.isoformat(), digest, payload,
                    _now(), provenance.approved_by, *key,
                ),
            )
            return "revised"
        written = conn.execute(
            "INSERT INTO wb_documents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)" + self._dedupe_sql("evidence_id"),
            (
                document.evidence_id, *key, document.published_at.isoformat(), digest, payload,
                _now(), provenance.approved_by,
            ),
        )
        return "inserted" if written.rowcount else "duplicate"

    def list_documents(self, workspace_id: str) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT document FROM wb_documents WHERE workspace_id=?
                ORDER BY published_at DESC, evidence_id LIMIT 1000
                """,
                (workspace_id,),
            ).fetchall()
        return [_project_evidence(json.loads(row["document"])) for row in rows]

    def create_event(self, workspace_id: str, user_id: str, payload: EventInput) -> dict:
        start, end = _publication_window(payload)
        with self._connection(write=True) as conn:
            event, _ = self._upsert_event(conn, workspace_id, user_id, payload.subject, payload.theme, start, end)
            return event

    def _upsert_event(
        self, conn: sqlite3.Connection, workspace_id: str, user_id: str,
        subject: str, theme: str, start: str, end: str,
    ) -> tuple[dict, bool]:
        key = fingerprint([normalize(subject), theme_key(theme), start, end])
        new_id = uuid4().hex
        conn.execute(
            "INSERT INTO wb_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)" + self._dedupe_sql("event_id"),
            (new_id, workspace_id, key, subject, theme, start, end, _now(), user_id),
        )
        row = conn.execute(
            "SELECT * FROM wb_events WHERE workspace_id=? AND event_key=?", (workspace_id, key),
        ).fetchone()
        return self._event_detail(conn, row), row["event_id"] == new_id

    @staticmethod
    def _documents_in_window(
        conn: sqlite3.Connection, workspace_id: str, start: str, end: str,
    ) -> Iterator[Document]:
        rows = conn.execute(
            """
            SELECT document FROM wb_documents WHERE workspace_id=? AND published_at BETWEEN ? AND ?
            ORDER BY published_at, source_type, source_record_id
            """,
            (workspace_id, start, end),
        )
        for row in rows:
            yield Document.model_validate_json(row["document"])

    def run_monitor(self, workspace_id: str, user_id: str, payload: MonitoringInput) -> dict:
        start, end = _publication_window(payload)
        subject_filter = normalize(payload.subject) if payload.subject else None
        theme_filter = theme_key(payload.theme) if payload.theme else None
        groups: dict[tuple[str, str], list[Document]] = defaultdict(list)
        candidates: dict[tuple[str, str], str] = {}
        scanned_documents = 0
        with self._connection() as conn:
            for doc in self._documents_in_window(conn, workspace_id, start, end):
                scanned_documents += 1
                brand = normalize(doc.brand)
                scopes = {brand: (doc.brand, brand)}
                for model in doc.models:
                    scopes[f"{brand} {normalize(model)}"] = (f"{doc.brand} {model}", normalize(model))
                for theme in document_themes(doc):
                    if theme_filter is not None and theme != theme_filter:
                        continue
                    for scope, (label, alias) in scopes.items():
                        if subject_filter is not None and subject_filter not in {scope, alias}:
                            continue
                        group = (scope, theme)
                        groups[group].append(doc)
                        # Unfiltered runs prefer models. A brand-only record also opens its brand scope.
                        if subject_filter is not None or scope != brand or not doc.models:
                            candidates.setdefault(group, label)

        created = 0
        events = []
        with self._connection(write=True) as conn:
            for group, label in sorted(candidates.items()):
                risk = risk_for(tuple(groups[group]))
                if risk["level"] not in {"medium", "high"}:
                    continue
                event, inserted = self._upsert_event(conn, workspace_id, user_id, label, group[1], start, end)
                events.append({**event, "risk": risk})
                created += int(inserted)
        return {
            "scanned_documents": scanned_documents, "scanned_groups": len(candidates),
            "created": created, "existing": len(events) - created, "events": events,
        }

    def list_events(self, workspace_id: str) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM wb_events WHERE workspace_id=? ORDER BY created_at DESC LIMIT 1000",
                (workspace_id,),
            ).fetchall()
            return [self._event_detail(conn, row) for row in rows]

    def get_event(self, workspace_id: str, event_id: str) -> dict:
        with self._connection() as conn:
            return self._event_detail(conn, self._event_row(conn, workspace_id, event_id))

    def _event_row(
        self, conn: sqlite3.Connection, workspace_id: str, event_id: str, *, lock: bool = False,
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM wb_events WHERE workspace_id=? AND event_id=?" + (self._write_lock if lock else ""),
            (workspace_id, event_id),
        ).fetchone()
        if row is None:
            raise LookupError("未找到专题")
        return row

    @staticmethod
    def _event_dict(row: sqlite3.Row) -> dict:
        return {key: row[key] for key in (
            "event_id", "subject", "theme", "window_start", "window_end", "created_at",
        )}

    @classmethod
    def _event_detail(cls, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        versions = conn.execute(
            """
            SELECT report_id, version, status FROM wb_reports
            WHERE event_id=? ORDER BY version DESC
            """,
            (row["event_id"],),
        ).fetchall()
        return {
            **cls._event_dict(row),
            "current_report_id": versions[0]["report_id"] if versions else None,
            "report_versions": [dict(version) for version in versions],
        }

    def enqueue_job(self, workspace_id: str, user_id: str, event_id: str, request_id: str) -> dict:
        with self._connection(write=True) as conn:
            event = self._event_row(conn, workspace_id, event_id, lock=True)
            job = conn.execute(
                "SELECT * FROM wb_jobs WHERE event_id=? AND request_id=?", (event_id, request_id),
            ).fetchone()
            if job:
                return self._job_dict(job)
            subject, theme = normalize(event["subject"]), theme_key(event["theme"])
            evidence = []
            for document in self._documents_in_window(conn, workspace_id, event["window_start"], event["window_end"]):
                if matches(document, subject, theme):
                    evidence.append(document.model_dump(mode="json"))
                    if len(evidence) > MAX_SNAPSHOT_ROWS:
                        raise WorkbenchConflict("匹配证据超过快照上限，请缩小专题范围")
            snapshot_id = fingerprint({
                "event_id": event_id, "window_end": event["window_end"], "evidence": evidence,
            })
            snapshot_payload = json_text(evidence)
            if any(doc.get("passages") for doc in evidence) and len(snapshot_payload.encode("utf-8")) > 8 * 1024 * 1024:
                raise WorkbenchConflict("证据快照超过 8 MiB，请缩小专题范围")
            version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM wb_jobs WHERE event_id=?", (event_id,),
            ).fetchone()[0]
            job_id = uuid4().hex
            conn.execute(
                """
                INSERT INTO wb_jobs (
                    job_id, event_id, request_id, version, status, snapshot_id, evidence, created_at, created_by
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (job_id, event_id, request_id, version, snapshot_id, snapshot_payload, _now(), user_id),
            )
            return self._job_dict(self._job_row(conn, workspace_id, job_id))

    def _job_row(
        self, conn: sqlite3.Connection, workspace_id: str, job_id: str, *, lock: bool = False,
    ) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT j.* FROM wb_jobs j JOIN wb_events e ON j.event_id=e.event_id
            WHERE e.workspace_id=? AND j.job_id=?
            """ + (self._write_lock if lock else ""),
            (workspace_id, job_id),
        ).fetchone()
        if row is None:
            raise LookupError("未找到研判任务")
        return row

    @staticmethod
    def _job_dict(row: sqlite3.Row) -> dict:
        return {key: row[key] for key in (
            "job_id", "event_id", "status", "report_id", "version", "error", "snapshot_id", "created_at",
        )}

    def get_job(self, workspace_id: str, job_id: str) -> dict:
        with self._connection() as conn:
            return self._job_dict(self._job_row(conn, workspace_id, job_id))

    def requeue_job(self, workspace_id: str, job_id: str) -> dict:
        with self._connection(write=True) as conn:
            job = self._job_row(conn, workspace_id, job_id, lock=True)
            expired = job["status"] == "running" and job["lease_until"] <= time.time()
            if job["status"] == "failed" or expired:
                conn.execute(
                    """
                    UPDATE wb_jobs SET status='queued', error=NULL, lease_token=NULL, lease_until=NULL
                    WHERE job_id=?
                    """,
                    (job_id,),
                )
                job = self._job_row(conn, workspace_id, job_id)
            return self._job_dict(job)

    def run_pending_jobs(
        self, limit: int = 10, *, on_snapshot: Callable[[str, dict], None] | None = None,
    ) -> int:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT j.job_id, e.workspace_id FROM wb_jobs j JOIN wb_events e ON j.event_id=e.event_id
                WHERE j.status='queued' OR (j.status='running' AND j.lease_until<=?)
                ORDER BY j.created_at LIMIT ?
                """,
                (time.time(), limit),
            ).fetchall()
        claimed = 0
        for row in rows:
            workspace_id, job_id = row["workspace_id"], row["job_id"]
            if on_snapshot is None:
                ran = self.run_job(workspace_id, job_id)
            else:
                ran = self.run_job(workspace_id, job_id, on_started=partial(on_snapshot, workspace_id))
                if ran:
                    on_snapshot(workspace_id, self.get_job(workspace_id, job_id))
            claimed += int(ran)
        return claimed

    def run_job(
        self, workspace_id: str, job_id: str, *, on_started: Callable[[dict], None] | None = None,
    ) -> bool:
        token = uuid4().hex
        now = time.time()
        with self._connection(write=True) as conn:
            job = self._job_row(conn, workspace_id, job_id, lock=True)
            if job["status"] == "completed":
                return False
            if job["status"] == "running" and job["lease_until"] > now:
                return False
            conn.execute(
                "UPDATE wb_jobs SET status='running', lease_token=?, lease_until=?, error=NULL WHERE job_id=?",
                (token, now + 300, job_id),
            )
            event = self._event_dict(self._event_row(conn, workspace_id, job["event_id"]))
        try:
            if on_started is not None:
                on_started(self._job_dict(job) | {"status": "running", "error": None})
            docs = tuple(Document.model_validate(doc) for doc in json.loads(job["evidence"]))
            allowed = {doc.evidence_id for doc in docs}
            official = {doc.evidence_id for doc in docs if is_verified_notice(doc)}
            risk = risk_for(docs)
            result = self._run_analysis(AnalysisInput(event=event, evidence=docs, snapshot_id=job["snapshot_id"]))
            if any(not set(finding.evidence_ids) <= allowed for finding in result.findings):
                raise ValueError("Analysis cited an evidence ID outside the snapshot")
            if any(
                finding.status == "official_notice" and not set(finding.evidence_ids) <= official
                for finding in result.findings
            ):
                raise ValueError("Official findings must cite catalogued official notices")
            serialized_result = result.model_dump(mode="json")
            with self._connection(write=True) as conn:
                self._event_row(conn, workspace_id, job["event_id"], lock=True)
                report_id = uuid4().hex
                changed = conn.execute(
                    """
                    UPDATE wb_jobs SET status='completed', report_id=?, lease_token=NULL, lease_until=NULL
                    WHERE job_id=? AND lease_token=?
                    """,
                    (report_id, job_id, token),
                )
                if changed.rowcount:
                    conn.execute(
                        """
                        INSERT INTO wb_reports
                        (report_id, job_id, event_id, version, status, analysis, risk, created_at)
                        VALUES (?, ?, ?, ?, 'pending_review', ?, ?, ?)
                        """,
                        (
                            report_id, job_id, job["event_id"], job["version"],
                            json_text(serialized_result), json_text(risk), _now(),
                        ),
                    )
        except Exception:
            logger.exception("Workbench research job failed (%s)", job_id)
            with self._connection(write=True) as conn:
                conn.execute(
                    """
                    UPDATE wb_jobs SET status='failed', error=?, lease_token=NULL, lease_until=NULL
                    WHERE job_id=? AND lease_token=?
                    """,
                    ("研判失败，可重新执行原任务。", job_id, token),
                )
        return True

    def _report_row(
        self, conn: sqlite3.Connection, workspace_id: str, report_id: str, *, lock: bool = False,
    ) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT r.*, j.snapshot_id, j.evidence, e.subject, e.theme, e.window_start, e.window_end
            FROM wb_reports r JOIN wb_events e ON r.event_id=e.event_id JOIN wb_jobs j ON r.job_id=j.job_id
            WHERE e.workspace_id=? AND r.report_id=?
            """ + (self._write_lock if lock else ""),
            (workspace_id, report_id),
        ).fetchone()
        if row is None:
            raise LookupError("未找到报告")
        return row

    @staticmethod
    def _report_dict(row: sqlite3.Row) -> dict:
        report = {key: row[key] for key in (
            "report_id", "job_id", "event_id", "version", "status", "created_at", "snapshot_id",
            "subject", "theme", "window_start", "window_end", "reviewed_by", "reviewed_at", "review_reason",
        )}
        report.update(json.loads(row["analysis"]))
        report["risk"] = json.loads(row["risk"])
        report["evidence"] = [_project_evidence(document) for document in json.loads(row["evidence"])]
        return report

    def get_report(self, workspace_id: str, report_id: str) -> dict:
        with self._connection() as conn:
            return self._report_dict(self._report_row(conn, workspace_id, report_id))

    def report_available(self, workspace_id: str, report_id: str) -> bool:
        with self._connection() as conn:
            return conn.execute(
                """
                SELECT 1 FROM wb_reports r JOIN wb_events e ON r.event_id=e.event_id
                WHERE e.workspace_id=? AND r.report_id=?
                """,
                (workspace_id, report_id),
            ).fetchone() is not None

    def get_report_version(self, workspace_id: str, event_id: str, version: int) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT r.report_id FROM wb_reports r JOIN wb_events e ON r.event_id=e.event_id
                WHERE e.workspace_id=? AND r.event_id=? AND r.version=?
                """,
                (workspace_id, event_id, version),
            ).fetchone()
            if row is None:
                raise LookupError("未找到报告")
            return self._report_dict(self._report_row(conn, workspace_id, row["report_id"]))

    def review_report(self, workspace_id: str, user_id: str, report_id: str, decision: str, reason: str) -> dict:
        with self._connection(write=True) as conn:
            report = self._report_row(conn, workspace_id, report_id)
            self._event_row(conn, workspace_id, report["event_id"], lock=True)
            report = self._report_row(conn, workspace_id, report_id, lock=True)
            current = conn.execute(
                "SELECT version FROM wb_reports WHERE event_id=? ORDER BY version DESC LIMIT 1" + self._write_lock,
                (report["event_id"],),
            ).fetchone()[0]
            if report["version"] != current:
                raise WorkbenchConflict("请审核当前报告版本")
            status = "approved" if decision == "approve" else "rejected"
            if report["status"] != "pending_review":
                if (
                    report["status"] == status and report["reviewed_by"] == user_id
                    and report["review_reason"] == reason
                ):
                    return self._report_dict(report)
                raise WorkbenchConflict("报告已经审核")
            risk = json.loads(report["risk"])
            if status == "approved" and risk["level"] == "unrated":
                raise WorkbenchConflict("报告缺少证据，需要补查后再批准")
            reviewed_at = _now()
            conn.execute(
                """
                UPDATE wb_reports SET status=?, reviewed_by=?, reviewed_at=?, review_reason=?
                WHERE report_id=?
                """,
                (status, user_id, reviewed_at, reason, report_id),
            )
            if status == "approved" and risk["level"] in {"medium", "high"}:
                alert = {"event_id": report["event_id"], "version": report["version"], "risk_level": risk["level"]}
                conn.execute(
                    "INSERT INTO wb_alerts VALUES (?, ?, 'pending', ?, ?)" + self._dedupe_sql("alert_id"),
                    (uuid4().hex, report_id, reviewed_at, json_text(alert)),
                )
            return self._report_dict(self._report_row(conn, workspace_id, report_id))

    def list_alerts(self, workspace_id: str) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT a.*, p.attempts, p.published_at, p.next_attempt_at, p.last_error
                FROM wb_alerts a JOIN wb_reports r ON a.report_id=r.report_id
                JOIN wb_events e ON r.event_id=e.event_id
                LEFT JOIN wb_alert_publication p ON p.alert_id=a.alert_id
                WHERE e.workspace_id=?
                ORDER BY a.created_at DESC LIMIT 1000
                """,
                (workspace_id,),
            ).fetchall()
        return [
            {
                "alert_id": row["alert_id"], "report_id": row["report_id"],
                "status": row["status"], "created_at": row["created_at"], **json.loads(row["payload"]),
                "broker": {
                    "state": row["status"], "attempts": row["attempts"] or 0,
                    "published_at": publication_time(row["published_at"]), "last_error": row["last_error"],
                    "next_attempt_at": publication_time(row["next_attempt_at"]) if row["status"] == "pending" else None,
                },
                "delivery": None,
            }
            for row in rows
        ]
