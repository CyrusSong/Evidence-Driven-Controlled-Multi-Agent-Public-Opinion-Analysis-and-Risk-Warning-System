"""Persist Kafka publication attempts for approved report outbox records."""

import argparse
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from app.workbench.alerts import MYSQL_PUBLICATION_SCHEMA, SQLITE_PUBLICATION_SCHEMA
from app.workbench.service import SCHEMA
from app.workbench_db import WORKBENCH_MYSQL_SCHEMA, Database
from app.workbench_kafka import kafka_connection_options

ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)

class AlertRelay:
    def __init__(
        self, database: Database, *, max_attempts: int = 5,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        self._db = database
        self._max_attempts = max_attempts
        self._clock = clock
        database.initialize(SCHEMA + SQLITE_PUBLICATION_SCHEMA, WORKBENCH_MYSQL_SCHEMA + MYSQL_PUBLICATION_SCHEMA)

    def step(self, send_confirmed: Callable[[str, dict], None]) -> bool:
        claimed = self._claim()
        if claimed is None:
            return False
        alert, token, attempts = claimed
        try:
            send_confirmed(alert["outbox_id"], alert)
        except Exception as exc:  # noqa: BLE001 - transport failures must update the lease
            self._finish(alert["outbox_id"], token, attempts, error=type(exc).__name__[:120])
        else:
            self._finish(alert["outbox_id"], token, attempts)
        return True

    def _claim(self) -> tuple[dict, str, int] | None:
        now = self._clock()
        lock = " FOR UPDATE SKIP LOCKED" if self._db.is_mysql else ""
        with self._db.connection(write=True) as conn:
            row = conn.execute(
                """
                SELECT a.*, p.attempts, e.workspace_id FROM wb_alerts a
                JOIN wb_reports r ON r.report_id=a.report_id
                JOIN wb_events e ON e.event_id=r.event_id
                LEFT JOIN wb_alert_publication p ON p.alert_id=a.alert_id
                WHERE a.status='pending' AND r.status='approved'
                AND COALESCE(p.lease_until, 0)<=? AND COALESCE(p.next_attempt_at, 0)<=?
                ORDER BY a.created_at, a.alert_id LIMIT 1
                """ + lock,
                (now, now),
            ).fetchone()
            if row is None:
                return None
            attempts = (row["attempts"] or 0) + 1
            if attempts > self._max_attempts:
                conn.execute("UPDATE wb_alerts SET status='failed' WHERE alert_id=?", (row["alert_id"],))
                conn.execute(
                    """
                    UPDATE wb_alert_publication SET lease_token=NULL, lease_until=NULL, last_error='ExpiredLease'
                    WHERE alert_id=?
                    """,
                    (row["alert_id"],),
                )
                return None
            token = uuid4().hex
            if row["attempts"] is None:
                conn.execute(
                    """
                    INSERT INTO wb_alert_publication (alert_id, attempts, lease_token, lease_until, next_attempt_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (row["alert_id"], attempts, token, now + 30, now),
                )
            else:
                conn.execute(
                    "UPDATE wb_alert_publication SET attempts=?, lease_token=?, lease_until=? WHERE alert_id=?",
                    (attempts, token, now + 30, row["alert_id"]),
                )
            payload = json.loads(row["payload"])
            return {
                **payload, "outbox_id": row["alert_id"], "report_id": row["report_id"],
                "workspace_id": row["workspace_id"],
                "event_type": "report.alert-approved.v1", "created_at": row["created_at"],
            }, token, attempts

    def _finish(self, alert_id: str, token: str, attempts: int, *, error: str | None = None) -> None:
        now = self._clock()
        with self._db.connection(write=True) as conn:
            lock = " FOR UPDATE" if self._db.is_mysql else ""
            conn.execute("SELECT alert_id FROM wb_alerts WHERE alert_id=?" + lock, (alert_id,)).fetchone()
            changed = conn.execute(
                """
                UPDATE wb_alert_publication
                SET published_at=?, last_error=?, next_attempt_at=?, lease_token=NULL, lease_until=NULL
                WHERE alert_id=? AND lease_token=?
                """,
                (None if error else now, error, now + min(2 ** attempts, 60), alert_id, token),
            )
            if not changed.rowcount:
                return
            if error is None or attempts >= self._max_attempts:
                status = "published" if error is None else "failed"
                conn.execute("UPDATE wb_alerts SET status=? WHERE alert_id=?", (status, alert_id))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one record and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    bootstrap = os.getenv("SHANGYU_KAFKA_BOOTSTRAP_SERVERS")
    if not bootstrap:
        parser.error("Configure SHANGYU_KAFKA_BOOTSTRAP_SERVERS before starting the relay")
    from kafka import KafkaProducer

    topic = os.getenv("SHANGYU_KAFKA_TOPIC", "shangyu.report-alerts.v1")
    data_dir = Path(os.getenv("SHANGYU_STATE_DIR", ROOT / "var/workbench"))
    database = Database(data_dir / "workbench.sqlite3", mysql_url=os.getenv("SHANGYU_MYSQL_URL"))
    relay = AlertRelay(database)
    producer = KafkaProducer(
        bootstrap_servers=bootstrap, acks="all", enable_idempotence=True,
        bootstrap_timeout_ms=5000, max_block_ms=5000, request_timeout_ms=5000,
        delivery_timeout_ms=10000,
        **kafka_connection_options(),
    )

    def send_confirmed(outbox_id: str, event: dict) -> None:
        producer.send(
            topic, key=outbox_id.encode("utf-8"),
            value=json.dumps(event, ensure_ascii=False).encode("utf-8"),
        ).get(timeout=12)

    try:
        while True:
            try:
                worked = relay.step(send_confirmed)
            except Exception:
                if args.once:
                    raise
                logger.exception("Alert relay state update failed")
                time.sleep(3)
                continue
            if args.once:
                return
            if not worked:
                time.sleep(1)
    finally:
        producer.close(timeout=3)


if __name__ == "__main__":
    main()
