"""Read publication and receipt state for authorized workbench alerts."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

SQLITE_PUBLICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_alert_publication (
    alert_id TEXT PRIMARY KEY REFERENCES wb_alerts(alert_id),
    attempts INTEGER NOT NULL, lease_token TEXT, lease_until REAL,
    next_attempt_at REAL NOT NULL, published_at REAL, last_error TEXT
);
"""
MYSQL_PUBLICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_alert_publication (
    alert_id VARCHAR(64) PRIMARY KEY, attempts INT NOT NULL,
    lease_token VARCHAR(64), lease_until DOUBLE,
    next_attempt_at DOUBLE NOT NULL, published_at DOUBLE, last_error VARCHAR(120),
    FOREIGN KEY (alert_id) REFERENCES wb_alerts(alert_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
"""


def publication_time(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


def receipt_status(channel, state, *, attempts=None, received_at=None, last_error=None, http_status=None) -> dict:
    return {
        "channel": channel, "state": state, "attempts": attempts, "received_at": received_at,
        "last_error": last_error, "http_status": http_status,
    }


class AlertReceiptReader:
    """Read the consumer's own SQLite file without changing receipts or offsets."""

    def __init__(
        self, path: str | Path, *, channel: Literal["local_inbox", "webhook"],
        workspace_id: str | None = None, recipient: str | None = None,
        topic: str | None = None,
    ) -> None:
        if channel == "webhook" and not (workspace_id and recipient):
            raise ValueError("Webhook receipt reads require a workspace and recipient")
        self._path = Path(path).resolve()
        self._channel = channel
        self._workspace_id = workspace_id
        self._recipient = recipient
        self._topic = topic

    def apply(self, workspace_id: str, alerts: list[dict]) -> None:
        if self._workspace_id and workspace_id != self._workspace_id:
            return
        eligible = {alert["alert_id"]: alert for alert in alerts if alert["status"] == "published"}
        for alert in eligible.values():
            alert["delivery"] = receipt_status(self._channel, "awaiting_receipt")
        if not eligible:
            return
        try:
            if not self._path.is_file():
                return
            receipts = self._read(workspace_id, list(eligible))
        except (OSError, sqlite3.Error):
            for alert in eligible.values():
                alert["delivery"] = receipt_status(self._channel, "unavailable")
            return
        for row in receipts:
            alert = eligible[row["outbox_id"]]
            if self._channel == "local_inbox":
                fields = ("report_id", "event_id", "version", "risk_level")
                if all(row[field] == alert[field] for field in fields):
                    alert["delivery"] = receipt_status(self._channel, "received", received_at=row["received_at"])
            else:
                alert["delivery"] = receipt_status(
                    self._channel, "received" if row["state"] == "sent" else row["state"],
                    attempts=row["attempts"], received_at=row["sent_at"],
                    last_error=row["last_error"], http_status=row["http_status"],
                )

    def _read(self, workspace_id: str, ids: list[str]) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as database:
            database.row_factory = sqlite3.Row
            rows = []
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                if self._channel == "local_inbox":
                    statement = f"""
                        SELECT outbox_id, report_id, event_id, version, risk_level, received_at
                        FROM wb_alert_receipts WHERE outbox_id IN ({placeholders})
                    """
                    parameters = batch
                    if self._topic:
                        statement += " AND topic=?"
                        parameters = [*batch, self._topic]
                else:
                    statement = f"""
                        SELECT outbox_id, state, attempts, last_error, http_status, sent_at
                        FROM wb_webhook_deliveries
                        WHERE outbox_id IN ({placeholders}) AND workspace_id=? AND recipient=?
                    """
                    parameters = [*batch, workspace_id, self._recipient]
                rows.extend(database.execute(statement, parameters).fetchall())
            return rows
