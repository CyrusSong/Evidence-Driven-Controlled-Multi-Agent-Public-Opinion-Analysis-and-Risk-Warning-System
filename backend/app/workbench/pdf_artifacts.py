"""Store and review immutable PDF versions in the workbench database."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from pydantic import ValidationError

from ..workbench_db import Database, IntegrityError
from .domain import Document, DocumentInput, fingerprint, json_text
from .pdf_parse import InvalidPdf, MAX_BYTES, PARSER_VERSION, parse_pdf, render_pdf_page
from .router import ReviewRequest

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_pdf_artifacts (
    artifact_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
    source_record_id TEXT NOT NULL, evidence_id TEXT NOT NULL UNIQUE,
    UNIQUE(workspace_id, source_record_id)
);
CREATE TABLE IF NOT EXISTS wb_pdf_versions (
    version_id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, version INTEGER NOT NULL,
    upload_key TEXT NOT NULL, sha256 TEXT NOT NULL, filename TEXT NOT NULL, file_bytes BLOB NOT NULL,
    metadata TEXT NOT NULL, page_count INTEGER NOT NULL, passages TEXT NOT NULL, warnings TEXT NOT NULL,
    parser_version TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, created_by TEXT NOT NULL,
    reviewed_at TEXT, reviewed_by TEXT, review_reason TEXT,
    UNIQUE(artifact_id, version), UNIQUE(artifact_id, upload_key),
    FOREIGN KEY (artifact_id) REFERENCES wb_pdf_artifacts(artifact_id)
);
"""
_MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_pdf_artifacts (
    artifact_id VARCHAR(32) PRIMARY KEY, workspace_id VARCHAR(128) NOT NULL,
    source_record_id VARCHAR(200) NOT NULL, evidence_id VARCHAR(32) NOT NULL UNIQUE,
    UNIQUE KEY wb_pdf_source (workspace_id, source_record_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_pdf_versions (
    version_id VARCHAR(32) PRIMARY KEY, artifact_id VARCHAR(32) NOT NULL, version INT NOT NULL,
    upload_key CHAR(64) NOT NULL, sha256 CHAR(64) NOT NULL, filename VARCHAR(200) NOT NULL, file_bytes LONGBLOB NOT NULL,
    metadata LONGTEXT NOT NULL, page_count INT NOT NULL, passages LONGTEXT NOT NULL, warnings LONGTEXT NOT NULL,
    parser_version VARCHAR(48) NOT NULL, status VARCHAR(24) NOT NULL,
    created_at VARCHAR(40) NOT NULL, created_by VARCHAR(128) NOT NULL,
    reviewed_at VARCHAR(40), reviewed_by VARCHAR(128), review_reason TEXT,
    UNIQUE KEY wb_pdf_version (artifact_id, version), UNIQUE KEY wb_pdf_upload (artifact_id, upload_key),
    FOREIGN KEY (artifact_id) REFERENCES wb_pdf_artifacts(artifact_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
"""
_VIEW = """
SELECT v.artifact_id, v.version_id, v.version, v.sha256, v.filename, v.page_count,
       v.metadata, v.warnings, v.parser_version, v.status, v.created_at, v.created_by,
       v.reviewed_at, v.reviewed_by, v.review_reason, a.evidence_id,
       (SELECT approved.version_id FROM wb_pdf_versions approved
        WHERE approved.artifact_id=a.artifact_id AND approved.status='approved'
        ORDER BY approved.version DESC LIMIT 1) AS approved_version_id
FROM wb_pdf_versions v JOIN wb_pdf_artifacts a ON a.artifact_id=v.artifact_id
"""
_PARSE_SLOTS = BoundedSemaphore(2)


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _filename(value: str | None) -> str:
    base = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = base[:-4] if base.lower().endswith(".pdf") else base
    safe = "".join(char for char in stem if char.isprintable()).strip(". ")[:190]
    return f"{safe or 'document'}.pdf"


def _as_dict(row, *, passages=None) -> dict:
    result = dict(row)
    result.update(json.loads(result.pop("metadata")))
    result["warnings"] = json.loads(result["warnings"])
    if passages is not None:
        result["passages"] = passages
    return result


class PdfArtifacts:
    def __init__(self, db_path: Path, mysql_url: str | None):
        self.db = Database(db_path, mysql_url=mysql_url)
        self.db.initialize(_SCHEMA, _MYSQL_SCHEMA)
        self._lock = " FOR UPDATE" if self.db.is_mysql else ""

    def _artifact(self, conn, workspace_id: str, artifact_id: str, *, lock=False):
        row = conn.execute(
            "SELECT * FROM wb_pdf_artifacts WHERE workspace_id=? AND artifact_id=?" + (self._lock if lock else ""),
            (workspace_id, artifact_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "PDF 资料不存在")
        return row

    def _version(self, conn, workspace_id: str, artifact_id: str, version_id: str) -> dict:
        parameters = (workspace_id, artifact_id, version_id)
        row = conn.execute(_VIEW + " WHERE a.workspace_id=? AND v.artifact_id=? AND v.version_id=?", parameters).fetchone()
        if row is None:
            raise HTTPException(404, "PDF 版本不存在")
        detail = conn.execute("SELECT passages FROM wb_pdf_versions WHERE version_id=?", (version_id,)).fetchone()
        return _as_dict(row, passages=json.loads(detail["passages"]))

    def list(self, workspace_id, artifact_id=None):
        with self.db.connection() as conn:
            if artifact_id:
                self._artifact(conn, workspace_id, artifact_id)
                rows = conn.execute(
                    _VIEW + " WHERE a.workspace_id=? AND a.artifact_id=? ORDER BY v.version DESC",
                    (workspace_id, artifact_id),
                )
            else:
                rows = conn.execute(_VIEW + """
                    WHERE a.workspace_id=? AND v.version=(
                        SELECT MAX(latest.version) FROM wb_pdf_versions latest WHERE latest.artifact_id=a.artifact_id
                    )
                    ORDER BY v.created_at DESC LIMIT 1000
                """, (workspace_id,))
            return [_as_dict(row) for row in rows]

    def save(self, identity, metadata, filename, content, artifact_id=None):
        workspace = identity.workspace_id
        source_id = metadata["source_record_id"]
        if artifact_id:
            with self.db.connection() as conn:
                artifact = self._artifact(conn, workspace, artifact_id)
            if artifact["source_record_id"] != source_id:
                raise HTTPException(409, "同一资料版本须沿用来源记录编号")
        version_id = uuid4().hex
        if not _PARSE_SLOTS.acquire(blocking=False):
            raise HTTPException(429, "PDF 解析任务繁忙，请稍后重试", headers={"Retry-After": "2"})
        try:
            parsed = parse_pdf(content, version_id)
        finally:
            _PARSE_SLOTS.release()
        checksum = sha256(content).hexdigest()
        upload_key = fingerprint([checksum, PARSER_VERSION, metadata, parsed.warnings])
        with self.db.connection(write=True) as conn:
            if artifact_id:
                artifact = self._artifact(conn, workspace, artifact_id, lock=True)
            else:
                on_duplicate = (
                    " ON DUPLICATE KEY UPDATE artifact_id=artifact_id" if self.db.is_mysql
                    else " ON CONFLICT(workspace_id, source_record_id) DO NOTHING"
                )
                conn.execute(
                    "INSERT INTO wb_pdf_artifacts (artifact_id, workspace_id, source_record_id, evidence_id) "
                    "VALUES (?, ?, ?, ?)" + on_duplicate,
                    (uuid4().hex, workspace, source_id, uuid4().hex),
                )
                artifact = conn.execute(
                    "SELECT * FROM wb_pdf_artifacts WHERE workspace_id=? AND source_record_id=?" + self._lock,
                    (workspace, source_id),
                ).fetchone()
            artifact_id = artifact["artifact_id"]
            existing = conn.execute(
                "SELECT version_id FROM wb_pdf_versions WHERE artifact_id=? AND upload_key=?",
                (artifact_id, upload_key),
            ).fetchone()
            if existing:
                return self._version(conn, workspace, artifact_id, existing["version_id"])
            number = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM wb_pdf_versions WHERE artifact_id=?", (artifact_id,),
            ).fetchone()[0]
            conn.execute("""
                INSERT INTO wb_pdf_versions (
                    version_id, artifact_id, version, upload_key, sha256, filename, file_bytes,
                    metadata, page_count, passages, warnings, parser_version, status, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?)
            """, (
                version_id, artifact_id, number, upload_key, checksum, filename, content,
                json_text(metadata), parsed.page_count, json_text(parsed.passages), json_text(parsed.warnings),
                PARSER_VERSION, _timestamp(), identity.user_id,
            ))
            return self._version(conn, workspace, artifact_id, version_id)

    def get(self, workspace_id: str, artifact_id: str, version_id: str) -> dict:
        with self.db.connection() as conn:
            return self._version(conn, workspace_id, artifact_id, version_id)

    def download(self, workspace_id: str, artifact_id: str, version_id: str):
        with self.db.connection() as conn:
            row = conn.execute("""
                SELECT v.filename, v.sha256, v.file_bytes, v.page_count FROM wb_pdf_versions v
                JOIN wb_pdf_artifacts a ON a.artifact_id=v.artifact_id
                WHERE a.workspace_id=? AND v.artifact_id=? AND v.version_id=?
            """, (workspace_id, artifact_id, version_id)).fetchone()
            if row is None:
                raise HTTPException(404, "PDF 版本不存在")
            return row

    def review(self, identity, artifact_id, version_id, payload) -> dict:
        workspace = identity.workspace_id
        with self.db.connection(write=True) as conn:
            artifact = self._artifact(conn, workspace, artifact_id, lock=True)
            document = self._version(conn, workspace, artifact_id, version_id)
            status = "approved" if payload.decision == "approve" else "rejected"
            if document["status"] != "pending_review":
                if (document["status"], document["reviewed_by"], document["review_reason"]) == (
                    status, identity.user_id, payload.reason,
                ):
                    return document
                raise HTTPException(409, "此版本已审核")
            if status == "approved":
                if not document["passages"]:
                    raise HTTPException(409, "没有可引用文字，请先提供有文字层的 PDF")
                newer = conn.execute("""
                    SELECT version_id FROM wb_pdf_versions
                    WHERE artifact_id=? AND status='approved' AND version>?
                """, (artifact_id, document["version"])).fetchone()
                if newer:
                    raise HTTPException(409, "已有更新的已批准版本")
                self._publish_document(conn, workspace, artifact, document, identity.user_id)
            conn.execute("""
                UPDATE wb_pdf_versions SET status=?, reviewed_at=?, reviewed_by=?, review_reason=?
                WHERE version_id=?
            """, (status, _timestamp(), identity.user_id, payload.reason, version_id))
            return self._version(conn, workspace, artifact_id, version_id)

    @staticmethod
    def _publish_document(conn, workspace, artifact, metadata, reviewer_id):
        fields = ("source_record_id", "source_url", "published_at", "brand", "models", "theme")
        document = Document(
            **{key: metadata[key] for key in fields}, source_type="authorized_document",
            text="\n\n".join(passage["text"] for passage in metadata["passages"])[:50_000],
            text_kind="pdf_extracted", evidence_id=artifact["evidence_id"], origin="import",
            artifact_id=artifact["artifact_id"], artifact_version_id=metadata["version_id"],
            passages=metadata["passages"],
        )
        current = conn.execute("""
            SELECT evidence_id FROM wb_documents
            WHERE workspace_id=? AND source_type=? AND source_record_id=?
        """, (workspace, document.source_type, document.source_record_id)).fetchone()
        if current and current["evidence_id"] != document.evidence_id:
            raise HTTPException(409, "来源记录编号已由现有授权资料使用")
        wire = json_text(document.model_dump(mode="json"))
        if current:
            conn.execute("""
                UPDATE wb_documents SET published_at=?, document=? WHERE workspace_id=? AND evidence_id=?
            """, (metadata["published_at"], wire, workspace, document.evidence_id))
        else:
            try:
                conn.execute("""
                    INSERT INTO wb_documents (
                        evidence_id, workspace_id, source_type, source_record_id, published_at,
                        content_key, document, imported_at, imported_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    document.evidence_id, workspace, document.source_type, document.source_record_id,
                    metadata["published_at"], fingerprint(["pdf_artifact", artifact["artifact_id"]]),
                    wire, _timestamp(), reviewer_id,
                ))
            except IntegrityError as error:
                raise HTTPException(409, "来源记录编号已由现有授权资料使用") from error


def create_pdf_router(*, db_path: Path, mysql_url: str | None, resolve_identity):
    router = APIRouter(prefix="/api/workbench/pdf-artifacts", tags=["workbench PDFs"])
    store = PdfArtifacts(db_path, mysql_url)

    @router.get("")
    def list_artifacts(identity=Depends(resolve_identity)):
        return {"artifacts": store.list(identity.workspace_id)}

    @router.post("", status_code=201)
    def upload(
        file: UploadFile,
        source_url: Annotated[str, Form()],
        source_record_id: Annotated[str, Form()],
        brand: Annotated[str, Form()],
        models: Annotated[str, Form()],
        theme: Annotated[str, Form()],
        published_at: Annotated[str, Form()],
        authorized: Annotated[bool, Form()] = False,
        artifact_id: Annotated[UUID | None, Form()] = None,
        identity=Depends(resolve_identity),
    ):
        if not authorized:
            raise HTTPException(422, "请确认拥有资料使用授权")
        try:
            metadata = DocumentInput(
                source_type="authorized_document", source_record_id=source_record_id, source_url=source_url,
                brand=brand, models=json.loads(models), theme=theme, published_at=published_at, text="PDF",
            ).model_dump(mode="json", include={
                "source_record_id", "source_url", "brand", "models", "theme", "published_at",
            })
        except (ValidationError, ValueError) as error:
            raise HTTPException(422, "请核对 PDF 的来源、日期、主题和型号列表") from error
        content = file.file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise HTTPException(413, "PDF 最大为 8 MiB")
        try:
            return store.save(identity, metadata, _filename(file.filename), content, artifact_id.hex if artifact_id else None)
        except InvalidPdf as error:
            raise HTTPException(422, str(error)) from error

    @router.get("/{artifact_id}/versions")
    def list_versions(artifact_id: UUID, identity=Depends(resolve_identity)):
        return {"versions": store.list(identity.workspace_id, artifact_id.hex)}

    @router.get("/{artifact_id}/versions/{version_id}")
    def version(artifact_id: UUID, version_id: UUID, identity=Depends(resolve_identity)):
        return store.get(identity.workspace_id, artifact_id.hex, version_id.hex)

    @router.get("/{artifact_id}/versions/{version_id}/download")
    def download(artifact_id: UUID, version_id: UUID, identity=Depends(resolve_identity)):
        row = store.download(identity.workspace_id, artifact_id.hex, version_id.hex)
        return Response(row["file_bytes"], media_type="application/pdf", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['filename'])}",
            "ETag": f"\"{row['sha256']}\"", "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    @router.get("/{artifact_id}/versions/{version_id}/pages/{page}/image")
    def page_image(artifact_id: UUID, version_id: UUID, page: int, identity=Depends(resolve_identity)):
        row = store.download(identity.workspace_id, artifact_id.hex, version_id.hex)
        if not 1 <= page <= row["page_count"]:
            raise HTTPException(404, "PDF 页码不存在")
        try:
            png = render_pdf_page(row["file_bytes"], page)
        except InvalidPdf as error:
            raise HTTPException(422, str(error)) from error
        return Response(png, media_type="image/png", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    @router.post("/{artifact_id}/versions/{version_id}/review")
    def review(artifact_id: UUID, version_id: UUID, payload: ReviewRequest, identity=Depends(resolve_identity)):
        if identity.role not in {"reviewer", "admin"}:
            raise HTTPException(403, "当前身份无权审核 PDF 资料")
        return store.review(identity, artifact_id.hex, version_id.hex, payload)

    return router
