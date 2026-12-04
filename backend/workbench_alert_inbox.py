"""Record approved alert receipts in the local pilot inbox."""

import argparse
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from app.workbench_db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_alert_receipts (
    outbox_id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    risk_level TEXT NOT NULL CHECK (risk_level IN ('medium', 'high')),
    created_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    topic TEXT NOT NULL,
    partition INTEGER NOT NULL,
    kafka_offset INTEGER NOT NULL,
    UNIQUE(topic, partition, kafka_offset)
);
"""
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")
_EVENT_TYPE = "report.alert-approved.v1"
_MAX_BODY_BYTES = 16_384
_DEFAULT_TOPIC = "shangyu.report-alerts.v1"


class InvalidAlert(ValueError):
    """A record cannot be durably acknowledged by the pilot inbox."""


class BrokerRecord(Protocol):
    key: bytes | None
    value: bytes | None
    topic: str
    partition: int
    offset: int


@dataclass(frozen=True)
class AlertNotice:
    outbox_id: str
    report_id: str
    event_id: str
    version: int
    risk_level: str
    created_at: str

    @classmethod
    def from_record(cls, record: BrokerRecord) -> "AlertNotice":
        if not record.key or not record.value or len(record.value) > _MAX_BODY_BYTES:
            raise InvalidAlert("Alert key or body is missing or exceeds the accepted size")
        try:
            key = record.key.decode("utf-8")
            event = json.loads(record.value)
        except (UnicodeError, ValueError, RecursionError):
            raise InvalidAlert("Alert is not valid UTF-8 JSON") from None
        if not isinstance(event, dict) or event.get("event_type") != _EVENT_TYPE:
            raise InvalidAlert("Alert event type is not supported")
        identifiers = (event.get("outbox_id"), event.get("report_id"), event.get("event_id"))
        if any(not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) for value in identifiers):
            raise InvalidAlert("Alert identifiers are invalid")
        if identifiers[0] != key:
            raise InvalidAlert("Alert key does not equal its outbox ID")
        version, risk = event.get("version"), event.get("risk_level")
        if type(version) is not int or not 1 <= version <= 2**31 - 1 or risk not in ("medium", "high"):
            raise InvalidAlert("Alert report version or risk level is invalid")
        created_at = event.get("created_at")
        try:
            created = datetime.fromisoformat(created_at)
        except (TypeError, ValueError):
            raise InvalidAlert("Alert timestamp is invalid") from None
        if created.utcoffset() is None:
            raise InvalidAlert("Alert timestamp must include its time zone")
        return cls(*identifiers, version, risk, created_at)


class AlertInbox:
    def __init__(self, path: str | Path) -> None:
        self._db = Database(path)
        self._db.initialize(_SCHEMA, "", sqlite_wal=False)

    def record(self, notice: AlertNotice, *, topic: str, partition: int, offset: int) -> bool:
        """Return True for a new durable receipt, False for a matching replay."""
        fields = (notice.report_id, notice.event_id, notice.version, notice.risk_level, notice.created_at)
        with self._db.connection(write=True) as connection:
            existing = connection.execute(
                "SELECT report_id, event_id, version, risk_level, created_at FROM wb_alert_receipts WHERE outbox_id=?",
                (notice.outbox_id,),
            ).fetchone()
            if existing is not None:
                if tuple(existing) != fields:
                    raise InvalidAlert("Alert outbox ID was reused with different receipt fields")
                return False
            connection.execute(
                """
                INSERT INTO wb_alert_receipts (
                    outbox_id, report_id, event_id, version, risk_level, created_at,
                    received_at, topic, partition, kafka_offset
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (notice.outbox_id, *fields, datetime.now(UTC).isoformat(), topic, partition, offset),
            )
            return True


def receive_record(inbox: AlertInbox, record: BrokerRecord, commit: Callable[[BrokerRecord], None]) -> bool:
    notice = AlertNotice.from_record(record)
    inserted = inbox.record(notice, topic=record.topic, partition=record.partition, offset=record.offset)
    commit(record)
    return inserted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument("--once", action="store_true")
    stop.add_argument("--max-records", type=int)
    parser.add_argument("--poll-timeout-ms", type=int, default=15000)
    args = parser.parse_args()
    if (args.max_records is not None and args.max_records < 1) or args.poll_timeout_ms < 1:
        parser.error("Record limit and poll timeout must be positive")
    bootstrap = os.getenv("SHANGYU_KAFKA_BOOTSTRAP_SERVERS")
    inbox_path = os.getenv("SHANGYU_ALERT_INBOX_PATH")
    if not bootstrap or not inbox_path:
        parser.error("Set SHANGYU_KAFKA_BOOTSTRAP_SERVERS and SHANGYU_ALERT_INBOX_PATH")

    from kafka import KafkaConsumer, OffsetAndMetadata, TopicPartition

    inbox = AlertInbox(inbox_path)
    topic = os.getenv("SHANGYU_KAFKA_TOPIC", _DEFAULT_TOPIC)
    group = os.getenv("SHANGYU_ALERT_INBOX_GROUP_ID", "shangyu-pilot-inbox-v1")
    consumer = KafkaConsumer(
        topic, bootstrap_servers=bootstrap, group_id=group, enable_auto_commit=False,
        auto_offset_reset="earliest", bootstrap_timeout_ms=10000,
    )

    def commit(record: BrokerRecord) -> None:
        partition = TopicPartition(record.topic, record.partition)
        consumer.commit({partition: OffsetAndMetadata(record.offset + 1, "", -1)})

    max_records = 1 if args.once else args.max_records
    received = 0
    try:
        while max_records is None or received < max_records:
            batches = consumer.poll(timeout_ms=args.poll_timeout_ms, max_records=1)
            if not batches and max_records is not None:
                raise SystemExit("No alert received before the inbox poll timeout")
            for batch in batches.values():
                for record in batch:
                    receive_record(inbox, record, commit)
                    received += 1
    except InvalidAlert as error:
        raise SystemExit(f"Inbox rejected a record and left its offset uncommitted. {error}") from None
    finally:
        consumer.close(autocommit=False)


if __name__ == "__main__":
    main()
