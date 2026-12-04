"""Durable storage for the local report chat, including per-session source snapshots."""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..workbench_db import CHAT_MYSQL_SCHEMA, Database
from .history_reference import matches_history_source

_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_chat_session (
    session_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL DEFAULT 'local-demo',
    model TEXT NOT NULL,
    as_of TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_chat_turn (
    session_id TEXT NOT NULL REFERENCES report_chat_session(session_id),
    ordinal INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    question TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, ordinal),
    UNIQUE (session_id, request_id)
);

CREATE TABLE IF NOT EXISTS report_chat_preference (
    scope_id TEXT PRIMARY KEY,
    detail_level TEXT NOT NULL CHECK (detail_level IN ('brief', 'standard', 'detailed')),
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS report_chat_local_preference (
    preference_id INTEGER PRIMARY KEY CHECK (preference_id = 1),
    detail_level TEXT NOT NULL CHECK (detail_level IN ('brief', 'standard', 'detailed'))
);
"""

DEFAULT_HISTORY_LIMIT = 12
HISTORICAL_SOURCE_KINDS = ("verified_notice", "public_incident_report")


class SessionNotFound(LookupError):
    pass


class RequestConflict(ValueError):
    pass


class SessionBusy(RuntimeError):
    pass


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _record_citation_history(history: dict, result: dict, report_id: str, ordinal: int) -> None:
    if result["state"].get("skill", {}).get("name") == "report-history-reference":
        return
    citations = [item for item in result["citations"] if item.get("report_id", report_id) == report_id]
    for kind in HISTORICAL_SOURCE_KINDS:
        if any(matches_history_source(item, kind) for item in citations):
            bounds = history.setdefault(kind, {"first": ordinal, "last": ordinal})
            bounds["last"] = ordinal


class ConversationStore:
    def __init__(self, db_path: str | Path, *, mysql_url: str | None = None) -> None:
        self._database = Database(db_path, mysql_url=mysql_url)
        self._database.initialize(_SCHEMA, CHAT_MYSQL_SCHEMA)
        if self._database.is_mysql:
            self._ensure_mysql_catalog_index()
        else:
            with self._database.connection(write=True) as connection:
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(report_chat_session)")}
                if "scope_id" not in columns:
                    connection.execute(
                        "ALTER TABLE report_chat_session ADD COLUMN scope_id TEXT NOT NULL DEFAULT 'local-demo'"
                    )
                connection.execute(
                    "INSERT OR IGNORE INTO report_chat_preference (scope_id, detail_level) "
                    "SELECT 'local-demo', detail_level FROM report_chat_local_preference"
                )
                connection.execute("DELETE FROM report_chat_local_preference")
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS report_chat_session_catalog
                    ON report_chat_session(scope_id, json_extract(state_json, '$.report_id'), updated_at, session_id)
                    """
                )

    def _ensure_mysql_catalog_index(self) -> None:
        with self._database.connection(write=True) as connection:
            # Several API replicas can start against the same pre-upgrade schema.
            lock = "CONCAT('workbench.chat.', SUBSTRING(SHA2(DATABASE(), 256), 1, 40))"
            acquired = connection.execute(f"SELECT GET_LOCK({lock}, 30)").fetchone()[0]
            if acquired != 1:
                raise RuntimeError("Could not lock the chat catalog schema")
            try:
                exists = connection.execute(
                    """
                    SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE()
                    AND TABLE_NAME='report_chat_session' AND INDEX_NAME='report_chat_session_catalog'
                    """
                ).fetchone()
                if exists is None:
                    connection.execute(
                        """
                        ALTER TABLE report_chat_session
                        ADD COLUMN catalog_report_id CHAR(32) GENERATED ALWAYS AS
                            (JSON_UNQUOTE(JSON_EXTRACT(state_json, '$.report_id'))) VIRTUAL,
                        ADD INDEX report_chat_session_catalog(scope_id, catalog_report_id, updated_at, session_id)
                        """
                    )
            finally:
                connection.execute(f"SELECT RELEASE_LOCK({lock})")

    @staticmethod
    def _session_row(
        connection, session_id: str, scope_id: str, *, lock: bool = False,
    ):
        row = connection.execute(
            "SELECT * FROM report_chat_session WHERE session_id = ? AND scope_id = ?" + (" FOR UPDATE" if lock else ""), (session_id, scope_id)
        ).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        return row

    @staticmethod
    def _read_session(connection, row, limit: int | None = None, before: int | None = None) -> dict[str, Any]:
        sql = """
            SELECT ordinal, request_id, question, result_json, created_at
            FROM report_chat_turn
            WHERE session_id = ?
        """
        parameters = (row["session_id"],)
        if before is not None:
            sql += " AND ordinal < ?"
            parameters += (before,)
        if limit is None:
            turns = connection.execute(sql + " ORDER BY ordinal", parameters)
        else:
            page = connection.execute(sql + " ORDER BY ordinal DESC LIMIT ?", (*parameters, limit + 1)).fetchall()
            turns = reversed(page[:limit])
        history = []
        for turn in turns:
            result = json.loads(turn["result_json"])
            history.append({
                "ordinal": turn["ordinal"],
                "request_id": turn["request_id"],
                "question": turn["question"],
                "answer": result["answer"],
                "evidence": result["citations"],
                "status": result["status"],
                "context_summary": result["context_summary"],
                "created_at": turn["created_at"],
            })
        state = json.loads(row["state_json"])
        result = {
            "session_id": row["session_id"],
            "model": state["model"],
            "as_of": state["as_of"],
            "initial_model": row["model"],
            "initial_as_of": row["as_of"],
            "snapshot_sha256": row["snapshot_sha256"],
            "report_id": state.get("report_id"),
            "state": state,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "turns": history,
        }
        if limit is not None:
            has_more = len(page) > limit
            result["history"] = {"has_more": has_more, "next_before": history[0]["ordinal"] if has_more else None}
        return result

    def create_session(
        self, snapshot: dict[str, Any], state: dict[str, Any], *, scope_id: str = "local-demo", limit: int | None = None,
    ) -> dict[str, Any]:
        session_id = str(uuid4())
        now = _now()
        if state.get("report_id"):
            state = {**state, "citation_history": {}}
        snapshot_json = _json(snapshot)
        snapshot_hash = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        with self._database.connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO report_chat_session (
                    session_id, scope_id, model, as_of, snapshot_json, snapshot_sha256, state_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, scope_id, state["model"], state["as_of"], snapshot_json, snapshot_hash,
                 _json(state), now, now),
            )
            return self._read_session(connection, self._session_row(connection, session_id, scope_id), limit)

    def read_session(
        self, session_id: str, *, scope_id: str = "local-demo", limit: int | None = None, before: int | None = None,
        authorize_report: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        with self._database.connection() as connection:
            row = self._session_row(connection, session_id, scope_id)
            self._authorize_session(json.loads(row["state_json"]), authorize_report)
            page_limit = DEFAULT_HISTORY_LIMIT if before is not None and limit is None else limit
            return self._read_session(connection, row, page_limit, before)

    def list_sessions(
        self, report_id: str, *, scope_id: str, limit: int, before: tuple[str, str] | None,
    ) -> list[dict[str, Any]]:
        report_key = "s.catalog_report_id" if self._database.is_mysql else "json_extract(s.state_json, '$.report_id')"
        sql = f"""
            SELECT s.session_id, s.updated_at, s.state_json,
                (SELECT SUBSTR(t.question, 1, 120) FROM report_chat_turn t
                 WHERE t.session_id=s.session_id ORDER BY t.ordinal LIMIT 1) AS first_question
            FROM report_chat_session s WHERE s.scope_id=? AND {report_key}=?
        """
        parameters = (scope_id, report_id)
        if before is not None:
            updated_at, session_id = before
            sql += " AND (s.updated_at < ? OR (s.updated_at = ? AND s.session_id < ?))"
            parameters += (updated_at, updated_at, session_id)
        with self._database.connection() as connection:
            rows = connection.execute(
                sql + " ORDER BY s.updated_at DESC, s.session_id DESC LIMIT ?", (*parameters, limit + 1),
            ).fetchall()
        return [
            {"session_id": row["session_id"], "updated_at": row["updated_at"],
             "turn_count": json.loads(row["state_json"])["turn_count"], "first_question": row["first_question"]}
            for row in rows
        ]

    @staticmethod
    def _authorize_session(state: dict, authorize_report: Callable[[str], None] | None) -> None:
        report_id = state.get("report_id")
        if report_id and authorize_report:
            authorize_report(report_id)

    def read_turn_citations(self, session_id: str, ordinal: int, *, scope_id: str) -> list[dict]:
        with self._database.connection() as connection:
            row = connection.execute(
                """
                SELECT t.result_json FROM report_chat_turn t
                JOIN report_chat_session s ON s.session_id = t.session_id
                WHERE t.session_id = ? AND s.scope_id = ? AND t.ordinal = ?
                """,
                (session_id, scope_id, ordinal),
            ).fetchone()
        if row is None:
            return []
        return json.loads(row["result_json"])["citations"]

    def read_turn_citation(self, session_id: str, ordinal: int, citation_index: int, *, scope_id: str) -> dict | None:
        citations = self.read_turn_citations(session_id, ordinal, scope_id=scope_id)
        return citations[citation_index] if citation_index < len(citations) else None

    @staticmethod
    def _rebuild_citation_history(connection, session_id: str, report_id: str) -> dict:
        history = {}
        turns = connection.execute(
            "SELECT ordinal, result_json FROM report_chat_turn WHERE session_id = ? ORDER BY ordinal",
            (session_id,),
        )
        for turn in turns:
            _record_citation_history(history, json.loads(turn["result_json"]), report_id, turn["ordinal"])
        return history

    def add_turn(
        self,
        session_id: str,
        request_id: str,
        question: str,
        answer: Callable[[str, dict[str, Any], dict[str, Any], str], dict[str, Any]],
        *,
        scope_id: str = 'local-demo',
        compare_report_id: str | None = None,
        limit: int | None = None,
        authorize_report: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        # Take a stable snapshot, run any model inference outside the write lock, and
        # retry against the new context if another request commits first.
        for _ in range(4):
            with self._database.connection() as connection:
                session = self._session_row(connection, session_id, scope_id)
                state_json = session["state_json"]
                state = json.loads(state_json)
                self._authorize_session(state, authorize_report)
                previous_turn = self._previous_turn(connection, session_id, request_id)
                if previous_turn is not None:
                    if not self._same_request(previous_turn, question, compare_report_id):
                        raise RequestConflict(request_id)
                    return self._read_session(connection, session, limit)
                report_id = state.get("report_id")
                history = state.get("citation_history")
                if report_id and history is None:
                    history = self._rebuild_citation_history(connection, session_id, report_id)
                    state["citation_history"] = history
                snapshot = json.loads(session["snapshot_json"])
                detail = self._detail_level(connection, scope_id) or "standard"

            result = answer(question, snapshot, state, detail)
            if compare_report_id is not None:
                result["requested_compare_report_id"] = compare_report_id
            with self._database.connection(write=True) as connection:
                session = self._session_row(connection, session_id, scope_id, lock=self._database.is_mysql)
                self._authorize_session(state, authorize_report)
                previous_turn = self._previous_turn(connection, session_id, request_id)
                if previous_turn is not None:
                    if not self._same_request(previous_turn, question, compare_report_id):
                        raise RequestConflict(request_id)
                    return self._read_session(connection, session, limit)
                if session["state_json"] != state_json:
                    continue
                ordinal = connection.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM report_chat_turn WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                next_state = result["state"]
                if report_id:
                    # The session holds only the latest compact index; turn rows keep the original citations.
                    result["state"] = {key: value for key, value in next_state.items() if key != "citation_history"}
                    _record_citation_history(history, result, report_id, ordinal)
                    next_state = {**result["state"], "citation_history": history}
                now = _now()
                connection.execute(
                    """
                    INSERT INTO report_chat_turn (
                        session_id, ordinal, request_id, question, result_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, ordinal, request_id, question, _json(result), now),
                )
                connection.execute(
                    "UPDATE report_chat_session SET state_json = ?, updated_at = ? WHERE session_id = ?",
                    (_json(next_state), now, session_id),
                )
                return self._read_session(connection, self._session_row(connection, session_id, scope_id), limit)
        raise SessionBusy(session_id)

    @staticmethod
    def _previous_turn(connection, session_id: str, request_id: str):
        return connection.execute(
            "SELECT question, result_json FROM report_chat_turn WHERE session_id = ? AND request_id = ?",
            (session_id, request_id),
        ).fetchone()

    @staticmethod
    def _same_request(previous_turn, question: str, compare_report_id: str | None) -> bool:
        return (
            previous_turn["question"] == question
            and json.loads(previous_turn["result_json"]).get("requested_compare_report_id") == compare_report_id
        )

    def delete_session(self, session_id: str, *, scope_id: str) -> None:
        with self._database.connection(write=True) as connection:
            self._session_row(connection, session_id, scope_id, lock=self._database.is_mysql)
            connection.execute("DELETE FROM report_chat_turn WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM report_chat_session WHERE session_id = ?", (session_id,))

    @staticmethod
    def _detail_level(connection, scope_id: str) -> str | None:
        row = connection.execute(
            "SELECT detail_level FROM report_chat_preference WHERE scope_id = ? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (scope_id, _now()),
        ).fetchone()
        return row["detail_level"] if row else None

    def read_detail_level(self, *, scope_id: str = "local-demo") -> str | None:
        with self._database.connection() as connection:
            return self._detail_level(connection, scope_id)

    def set_detail_level(
        self, detail_level: str, *, scope_id: str = "local-demo", expires_in_days: int | None = None
    ) -> None:
        expires_at = (
            (datetime.now(UTC) + timedelta(days=expires_in_days)).isoformat()
            if expires_in_days is not None else None
        )
        if self._database.is_mysql:
            update = "ON DUPLICATE KEY UPDATE detail_level = ?, expires_at = ?"
            values = (scope_id, detail_level, expires_at, detail_level, expires_at)
        else:
            update = (
                "ON CONFLICT (scope_id) DO UPDATE SET "
                "detail_level = excluded.detail_level, expires_at = excluded.expires_at"
            )
            values = (scope_id, detail_level, expires_at)
        with self._database.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO report_chat_preference (scope_id, detail_level, expires_at) VALUES (?, ?, ?) " + update,
                values,
            )

    def clear_detail_level(self, *, scope_id: str = "local-demo") -> None:
        with self._database.connection(write=True) as connection:
            connection.execute("DELETE FROM report_chat_preference WHERE scope_id = ?", (scope_id,))
