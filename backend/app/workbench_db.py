"""Connection and schema management for the workbench's SQLite and MySQL modes."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

try:
    import pymysql
except ImportError:  # SQLite remains usable without the optional MySQL driver.
    pymysql = None


IntegrityError = (sqlite3.IntegrityError,) if pymysql is None else (sqlite3.IntegrityError, pymysql.IntegrityError)


class MysqlRow(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class MysqlResult:
    def __init__(self, cursor) -> None:
        self.rowcount = cursor.rowcount
        self._rows = iter(MysqlRow(row) for row in (cursor.fetchall() if cursor.description else ()))

    def fetchone(self) -> MysqlRow | None:
        return next(self._rows, None)

    def fetchall(self) -> list[MysqlRow]:
        return list(self._rows)

    def __iter__(self) -> Iterator[MysqlRow]:
        return self._rows


class MysqlConnection:
    def __init__(self, raw_connection) -> None:
        self._raw_connection = raw_connection

    def execute(self, statement: str, parameters: tuple[Any, ...] = ()) -> MysqlResult:
        with self._raw_connection.cursor() as cursor:
            if parameters:
                cursor.execute(statement.replace("%", "%%").replace("?", "%s"), parameters)
            else:
                cursor.execute(statement)
            return MysqlResult(cursor)


class Database:
    def __init__(self, path: str | Path, *, mysql_url: str | None = None) -> None:
        self.path = Path(path)
        self.is_mysql = bool(mysql_url)
        self._mysql = {}
        if mysql_url:
            if pymysql is None:
                raise RuntimeError("Install PyMySQL to enable the MySQL workbench profile")
            url = urlsplit(mysql_url)
            if url.scheme not in {"mysql", "mysql+pymysql"} or not (url.hostname and url.username and url.path.strip("/")):
                raise ValueError("SHANGYU_MYSQL_URL must name a MySQL host, user and database")
            self._mysql = {
                "host": url.hostname,
                "port": url.port or 3306,
                "user": unquote(url.username),
                "password": unquote(url.password or ""),
                "database": unquote(url.path.lstrip("/")),
            }
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _open_mysql(self):
        return pymysql.connect(
            **self._mysql,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=5,
            read_timeout=15,
            write_timeout=15,
        )

    def initialize(self, sqlite_schema: str, mysql_schema: str, *, sqlite_wal: bool = True) -> None:
        if self.is_mysql:
            with closing(self._open_mysql()) as connection:
                with connection.cursor() as cursor:
                    for statement in mysql_schema.split(";"):
                        if statement.strip():
                            cursor.execute(statement)
                connection.commit()
        else:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection:
                connection.execute("PRAGMA journal_mode = WAL" if sqlite_wal else "PRAGMA journal_mode = DELETE")
                connection.executescript(sqlite_schema)

    @contextmanager
    def connection(self, *, write: bool = False):
        if self.is_mysql:
            with closing(self._open_mysql()) as connection:
                connection.begin()
                try:
                    yield MysqlConnection(connection)
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        else:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield connection


WORKBENCH_MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_documents (
    evidence_id VARCHAR(64) PRIMARY KEY, workspace_id VARCHAR(128) NOT NULL, source_type VARCHAR(40) NOT NULL,
    source_record_id VARCHAR(200) NOT NULL, published_at CHAR(10) NOT NULL, content_key CHAR(64) NOT NULL,
    document LONGTEXT NOT NULL, imported_at VARCHAR(40) NOT NULL, imported_by VARCHAR(128) NOT NULL,
    UNIQUE KEY wb_documents_source (workspace_id, source_type, source_record_id),
    UNIQUE KEY wb_documents_content (workspace_id, content_key),
    KEY wb_documents_window (workspace_id, published_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_events (
    event_id VARCHAR(64) PRIMARY KEY, workspace_id VARCHAR(128) NOT NULL, event_key CHAR(64) NOT NULL,
    subject VARCHAR(200) NOT NULL, theme VARCHAR(200) NOT NULL, window_start CHAR(10) NOT NULL, window_end CHAR(10) NOT NULL,
    created_at VARCHAR(40) NOT NULL, created_by VARCHAR(128) NOT NULL,
    UNIQUE KEY wb_events_key (workspace_id, event_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_jobs (
    job_id VARCHAR(64) PRIMARY KEY, event_id VARCHAR(64) NOT NULL,
    request_id VARCHAR(200) NOT NULL, version INT NOT NULL, status VARCHAR(24) NOT NULL,
    snapshot_id CHAR(64) NOT NULL, evidence LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL,
    created_by VARCHAR(128) NOT NULL, lease_token VARCHAR(64), lease_until DOUBLE, error TEXT, report_id VARCHAR(64),
    UNIQUE KEY wb_jobs_request (event_id, request_id), UNIQUE KEY wb_jobs_version (event_id, version),
    KEY wb_jobs_queue (status, lease_until, created_at),
    FOREIGN KEY (event_id) REFERENCES wb_events(event_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_reports (
    report_id VARCHAR(64) PRIMARY KEY, job_id VARCHAR(64) NOT NULL UNIQUE,
    event_id VARCHAR(64) NOT NULL, version INT NOT NULL,
    status VARCHAR(24) NOT NULL, analysis LONGTEXT NOT NULL, risk LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL,
    reviewed_by VARCHAR(128), reviewed_at VARCHAR(40), review_reason TEXT,
    UNIQUE KEY wb_reports_version (event_id, version),
    FOREIGN KEY (job_id) REFERENCES wb_jobs(job_id), FOREIGN KEY (event_id) REFERENCES wb_events(event_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS wb_alerts (
    alert_id VARCHAR(64) PRIMARY KEY, report_id VARCHAR(64) NOT NULL UNIQUE,
    status VARCHAR(24) NOT NULL, created_at VARCHAR(40) NOT NULL, payload LONGTEXT NOT NULL,
    FOREIGN KEY (report_id) REFERENCES wb_reports(report_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
"""


CHAT_MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_chat_session (
    session_id CHAR(36) PRIMARY KEY,
    scope_id VARCHAR(256) NOT NULL DEFAULT 'local-demo',
    model VARCHAR(200) NOT NULL, as_of CHAR(10) NOT NULL,
    snapshot_json LONGTEXT NOT NULL, snapshot_sha256 CHAR(64) NOT NULL, state_json LONGTEXT NOT NULL,
    created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS report_chat_turn (
    session_id CHAR(36) NOT NULL, ordinal INT NOT NULL,
    request_id VARCHAR(128) NOT NULL, question TEXT NOT NULL, result_json LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (session_id, ordinal), UNIQUE KEY report_chat_turn_request (session_id, request_id),
    FOREIGN KEY (session_id) REFERENCES report_chat_session(session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS report_chat_preference (
    scope_id VARCHAR(256) PRIMARY KEY, detail_level VARCHAR(10) NOT NULL, expires_at VARCHAR(40),
    CHECK (detail_level IN ('brief', 'standard', 'detailed'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
"""
