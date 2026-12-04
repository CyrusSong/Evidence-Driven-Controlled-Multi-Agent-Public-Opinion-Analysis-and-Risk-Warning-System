"""A persistent cursor for an operator-approved append-only evidence export."""

from __future__ import annotations

import json
import time
from codecs import BOM_UTF8
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from app.workbench_db import Database, IntegrityError

from .domain import Document, DocumentInput, Name, SourceProvenance, SourceType, fingerprint
from .service import WorkbenchService

_SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_ingestion_sources (
    workspace_id TEXT NOT NULL, source_key TEXT NOT NULL, config_sha256 TEXT NOT NULL,
    source_type TEXT NOT NULL, trust TEXT NOT NULL, approval_ref TEXT NOT NULL, approved_by TEXT NOT NULL,
    cursor_offset INTEGER NOT NULL, cursor_sha256 TEXT NOT NULL, failures INTEGER NOT NULL,
    next_retry_at REAL NOT NULL, registered_at TEXT NOT NULL, last_status TEXT NOT NULL,
    PRIMARY KEY(workspace_id, source_key)
);
CREATE TABLE IF NOT EXISTS wb_ingestion_runs (
    run_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, source_key TEXT NOT NULL,
    started_at TEXT NOT NULL, status TEXT NOT NULL, cursor_before INTEGER NOT NULL,
    cursor_after INTEGER NOT NULL, inserted INTEGER NOT NULL, revised INTEGER NOT NULL,
    duplicates INTEGER NOT NULL, error TEXT
);
CREATE INDEX IF NOT EXISTS wb_ingestion_run_history ON wb_ingestion_runs(workspace_id, source_key, started_at);
CREATE TABLE IF NOT EXISTS wb_ingestion_revisions (
    workspace_id TEXT NOT NULL, source_key TEXT NOT NULL, source_record_id TEXT NOT NULL,
    revision INTEGER NOT NULL, content_sha256 TEXT NOT NULL, evidence_id TEXT, run_id TEXT NOT NULL,
    PRIMARY KEY(workspace_id, source_key, source_record_id, revision)
);
"""
_MYSQL_SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_ingestion_sources (
    workspace_id VARCHAR(128) NOT NULL, source_key VARCHAR(200) NOT NULL, config_sha256 CHAR(64) NOT NULL,
    source_type VARCHAR(40) NOT NULL, trust VARCHAR(20) NOT NULL, approval_ref VARCHAR(200) NOT NULL,
    approved_by VARCHAR(200) NOT NULL, cursor_offset BIGINT NOT NULL, cursor_sha256 CHAR(64) NOT NULL,
    failures INT NOT NULL, next_retry_at DOUBLE NOT NULL, registered_at VARCHAR(40) NOT NULL,
    last_status VARCHAR(20) NOT NULL, PRIMARY KEY(workspace_id, source_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_ingestion_runs (
    run_id VARCHAR(64) PRIMARY KEY, workspace_id VARCHAR(128) NOT NULL, source_key VARCHAR(200) NOT NULL,
    started_at VARCHAR(40) NOT NULL, status VARCHAR(20) NOT NULL, cursor_before BIGINT NOT NULL,
    cursor_after BIGINT NOT NULL, inserted INT NOT NULL, revised INT NOT NULL, duplicates INT NOT NULL,
    error VARCHAR(240), KEY wb_ingestion_run_history(workspace_id, source_key, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_ingestion_revisions (
    workspace_id VARCHAR(128) NOT NULL, source_key VARCHAR(200) NOT NULL, source_record_id VARCHAR(200) NOT NULL,
    revision INT NOT NULL, content_sha256 CHAR(64) NOT NULL, evidence_id VARCHAR(64), run_id VARCHAR(64) NOT NULL,
    PRIMARY KEY(workspace_id, source_key, source_record_id, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
"""
_EMPTY_SHA256 = sha256().hexdigest()
_MAX_LINE_BYTES = 512 * 1024
_FEED_ERRORS = (OSError, ValueError) + IntegrityError
Revision = Annotated[int, Field(ge=1, le=2_147_483_647, strict=True)]


class FeedError(ValueError):
    """A configured source cannot advance its cursor."""


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_key: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")]
    workspace_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    path: Path
    source_type: SourceType
    approval_ref: Name
    approved_by: Name
    trust: Literal["reported", "official_notice"] = "reported"
    poll_seconds: Annotated[int, Field(ge=1, le=3600)] = 15
    batch_rows: Annotated[int, Field(ge=1, le=1000)] = 100

    @model_validator(mode="after")
    def validate_trust(self):
        if self.trust == "official_notice" and self.source_type != "official_recall":
            raise ValueError("Official provenance requires an approved recall feed")
        return self

    @property
    def identity(self) -> tuple[str, str]:
        return self.workspace_id, self.source_key

    @property
    def approval_digest(self) -> str:
        return fingerprint(self.model_dump(mode="json", exclude={"poll_seconds", "batch_rows"}))


class FeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: Revision
    document: DocumentInput


@dataclass(frozen=True, slots=True)
class FeedBatch:
    entries: list[FeedEntry]
    offset: int
    prefix_sha256: str


def load_source_config(path: Path) -> SourceConfig:
    config = SourceConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
    feed_path = (path.resolve().parent / config.path).resolve()
    return config.model_copy(update={"path": feed_path})


def read_feed(config: SourceConfig, offset: int, expected_sha: str) -> FeedBatch:
    digest = sha256()
    entries: list[FeedEntry] = []
    with config.path.open("rb") as source:
        remaining = offset
        while remaining:
            block = source.read(min(remaining, 64 * 1024))
            if not block:
                raise FeedError("Previously committed feed was truncated")
            digest.update(block)
            remaining -= len(block)
        if digest.hexdigest() != expected_sha:
            raise FeedError("Previously committed feed bytes changed")
        next_offset = offset
        for _ in range(config.batch_rows):
            line = source.readline(_MAX_LINE_BYTES + 1)
            if len(line) > _MAX_LINE_BYTES:
                raise FeedError(f"Record at byte {next_offset} exceeds the feed line size")
            if not line.endswith(b"\n"):
                break
            try:
                contents = line.removeprefix(BOM_UTF8) if next_offset == 0 else line
                entry = FeedEntry.model_validate_json(contents)
            except ValidationError as error:
                raise FeedError(f"Record at byte {next_offset} has invalid fields") from error
            if entry.document.source_type != config.source_type:
                raise FeedError(f"Record at byte {next_offset} disagrees with the registered source type")
            entries.append(entry)
            digest.update(line)
            next_offset += len(line)
    return FeedBatch(entries, next_offset, digest.hexdigest())


class SourceRegistry:
    def __init__(self, db_path: Path | str, *, mysql_url: str | None = None) -> None:
        self._db = Database(db_path, mysql_url=mysql_url)
        self._db.initialize(_SOURCE_SCHEMA, _MYSQL_SOURCE_SCHEMA)
        self._lock = " FOR UPDATE" if self._db.is_mysql else ""

    def _source_row(self, conn, identity: tuple[str, str], *, lock: bool = False):
        return conn.execute(
            "SELECT * FROM wb_ingestion_sources WHERE workspace_id=? AND source_key=?"
            + (self._lock if lock else ""),
            identity,
        ).fetchone()

    def register(self, config: SourceConfig) -> None:
        conflict = (
            "ON DUPLICATE KEY UPDATE source_key=source_key" if self._db.is_mysql else "ON CONFLICT DO NOTHING"
        )
        with self._db.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO wb_ingestion_sources VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, ?, 'registered')
                """ + conflict,
                (
                    *config.identity, config.approval_digest, config.source_type, config.trust,
                    config.approval_ref, config.approved_by, _EMPTY_SHA256, self._timestamp(),
                ),
            )
            actual = self._source_row(conn, config.identity, lock=True)
            if actual["config_sha256"] != config.approval_digest:
                raise FeedError("Registration differs from the recorded source authorization")

    def list_sources(self, workspace_id: str) -> list[dict]:
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT source_key, source_type, trust, approval_ref, approved_by, cursor_offset,
                    failures, next_retry_at, registered_at, last_status
                FROM wb_ingestion_sources WHERE workspace_id=? ORDER BY registered_at, source_key
                """,
                (workspace_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_runs(self, workspace_id: str, source_key: str) -> list[dict]:
        with self._db.connection() as conn:
            if self._source_row(conn, (workspace_id, source_key)) is None:
                raise LookupError("未找到采集来源")
            rows = conn.execute(
                """
                SELECT run_id, source_key, started_at, status, cursor_before, cursor_after,
                    inserted, revised, duplicates, error
                FROM wb_ingestion_runs WHERE workspace_id=? AND source_key=?
                ORDER BY started_at DESC, run_id DESC LIMIT 100
                """,
                (workspace_id, source_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def sync_once(
        self, config: SourceConfig, workbench: WorkbenchService, *, clock: Callable[[], float] = time.time,
    ) -> dict:
        with self._db.connection() as conn:
            source = self._source_row(conn, config.identity)
        if source is None or source["config_sha256"] != config.approval_digest:
            raise FeedError("Source must match its registered authorization")
        if source["next_retry_at"] > clock():
            return {"status": "backoff", "source_key": config.source_key, "next_retry_at": source["next_retry_at"]}
        offset = source["cursor_offset"]
        try:
            batch = read_feed(config, offset, source["cursor_sha256"])
            if not batch.entries:
                if source["failures"]:
                    self._recover_idle(config, source)
                return {"status": "idle", "source_key": config.source_key, "cursor_offset": offset}
            return self._commit_batch(config, workbench, batch, offset)
        except _FEED_ERRORS as error:
            message = str(error) if isinstance(error, FeedError) else type(error).__name__
            return self._fail(config, offset, message, clock())

    def _recover_idle(self, config: SourceConfig, source) -> None:
        with self._db.connection(write=True) as conn:
            conn.execute(
                """
                UPDATE wb_ingestion_sources SET failures=0, next_retry_at=0, last_status='idle'
                WHERE workspace_id=? AND source_key=? AND cursor_offset=? AND next_retry_at=?
                """,
                (*config.identity, source["cursor_offset"], source["next_retry_at"]),
            )

    def _commit_batch(
        self, config: SourceConfig, workbench: WorkbenchService, batch: FeedBatch, offset: int,
    ) -> dict:
        counts = {"inserted": 0, "revised": 0, "duplicates": 0}
        run_id = uuid4().hex
        with self._db.connection(write=True) as conn:
            actual = self._source_row(conn, config.identity, lock=True)
            if actual["cursor_offset"] != offset:
                return {"status": "advanced", "source_key": config.source_key}
            for entry in batch.entries:
                outcome = self._apply_entry(conn, config, workbench, entry, run_id)
                counts[outcome] += 1
            conn.execute(
                """
                UPDATE wb_ingestion_sources SET cursor_offset=?, cursor_sha256=?, failures=0, next_retry_at=0,
                    last_status='completed' WHERE workspace_id=? AND source_key=?
                """,
                (batch.offset, batch.prefix_sha256, *config.identity),
            )
            self._log_run(conn, run_id, config, "completed", offset, batch.offset, counts)
        return {"status": "completed", "source_key": config.source_key, "run_id": run_id,
                "cursor_offset": batch.offset, **counts}

    def _apply_entry(
        self, conn, config: SourceConfig, workbench: WorkbenchService, entry: FeedEntry, run_id: str,
    ) -> str:
        source_record_id = entry.document.source_record_id
        key = (*config.identity, source_record_id)
        digest = fingerprint(entry.document.model_dump(mode="json"))
        previous = conn.execute(
            """
            SELECT revision, content_sha256 FROM wb_ingestion_revisions
            WHERE workspace_id=? AND source_key=? AND source_record_id=? AND revision=?
            """,
            (*key, entry.revision),
        ).fetchone()
        if previous is not None:
            if previous["content_sha256"] != digest:
                raise FeedError("A committed source revision has different content")
            return "duplicates"
        latest = conn.execute(
            """
            SELECT MAX(revision) FROM wb_ingestion_revisions
            WHERE workspace_id=? AND source_key=? AND source_record_id=?
            """,
            key,
        ).fetchone()[0]
        if latest is not None and entry.revision <= latest:
            raise FeedError("A new source revision must advance the existing revision")
        document = Document(
            **entry.document.model_dump(), evidence_id=uuid4().hex, origin="sync",
            provenance=SourceProvenance(
                source_key=config.source_key, revision=entry.revision,
                approval_ref=config.approval_ref, approved_by=config.approved_by,
                content_sha256=digest, trust=config.trust,
            ),
        )
        outcome = workbench.store_synced_document(conn, config.workspace_id, document)
        conn.execute(
            "INSERT INTO wb_ingestion_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*key, entry.revision, digest, None if outcome == "duplicate" else document.evidence_id, run_id),
        )
        return "duplicates" if outcome == "duplicate" else outcome

    def _fail(self, config: SourceConfig, offset: int, error: str, now: float) -> dict:
        run_id = uuid4().hex
        with self._db.connection(write=True) as conn:
            actual = self._source_row(conn, config.identity, lock=True)
            if actual["cursor_offset"] != offset:
                return {"status": "advanced", "source_key": config.source_key}
            if actual["next_retry_at"] > now:
                return {"status": "backoff", "source_key": config.source_key, "next_retry_at": actual["next_retry_at"]}
            failures = actual["failures"] + 1
            next_retry = now + min(config.poll_seconds * 2 ** min(failures - 1, 5), 300)
            conn.execute(
                """
                UPDATE wb_ingestion_sources SET failures=?, next_retry_at=?, last_status='failed'
                WHERE workspace_id=? AND source_key=?
                """,
                (failures, next_retry, *config.identity),
            )
            self._log_run(conn, run_id, config, "failed", offset, offset, {}, error)
        return {"status": "failed", "source_key": config.source_key, "run_id": run_id,
                "error": error, "next_retry_at": next_retry}

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(UTC).isoformat()

    def _log_run(self, conn, run_id, config, status, before, after, counts, error=None) -> None:
        conn.execute(
            "INSERT INTO wb_ingestion_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, *config.identity, self._timestamp(), status, before, after,
                counts.get("inserted", 0), counts.get("revised", 0), counts.get("duplicates", 0), error,
            ),
        )


def create_source_router(
    *, db_path: Path | str, mysql_url: str | None = None, resolve_identity: Callable,
) -> APIRouter:
    registry = SourceRegistry(db_path, mysql_url=mysql_url)
    router = APIRouter(prefix="/api/workbench/sources", tags=["sources"])

    @router.get("")
    def sources(identity=Depends(resolve_identity)):
        return {"sources": registry.list_sources(identity.workspace_id)}

    @router.get("/{source_key}/runs")
    def source_runs(source_key: str, identity=Depends(resolve_identity)):
        try:
            return {"runs": registry.list_runs(identity.workspace_id, source_key)}
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    return router
