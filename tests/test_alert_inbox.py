import json
import sqlite3
from dataclasses import dataclass

import pytest
from workbench_alert_inbox import AlertInbox, InvalidAlert, receive_record


@dataclass(frozen=True)
class Record:
    key: bytes | None
    value: bytes | None
    offset: int
    topic: str = "pilot-alerts"
    partition: int = 0


def event(offset=0, *, key=b"outbox-1", **changes):
    payload = {
        "outbox_id": "outbox-1",
        "report_id": "report-1",
        "event_id": "event-1",
        "version": 1,
        "risk_level": "medium",
        "event_type": "report.alert-approved.v1",
        "created_at": "2026-11-21T00:00:00+00:00",
    } | changes
    return Record(key, json.dumps(payload).encode("utf-8"), offset)


def receipts(path):
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT outbox_id, report_id, kafka_offset FROM wb_alert_receipts"
        ).fetchall()


def test_receipt_commits_before_checkpoint_and_replay_is_idempotent(tmp_path):
    path = tmp_path / "inbox.sqlite"
    inbox = AlertInbox(path)
    positions = []

    def commit(record):
        assert receipts(path) == [("outbox-1", "report-1", 0)]
        positions.append(record.offset + 1)

    assert receive_record(inbox, event(), commit) is True
    assert receive_record(AlertInbox(path), event(1), commit) is False
    assert positions == [1, 2]


@pytest.mark.parametrize("record", [
    Record(b"outbox-1", b"not JSON", 0),
    Record(None, b"{}", 0),
    event(key=b"wrong-key"),
    event(version=True),
    event(risk_level="low"),
    event(created_at="2026-11-21T00:00:00"),
    event(event_type="unknown"),
])
def test_invalid_record_does_not_write_or_checkpoint(tmp_path, record):
    path = tmp_path / "inbox.sqlite"
    commits = []
    with pytest.raises(InvalidAlert):
        receive_record(AlertInbox(path), record, commits.append)
    assert commits == []
    assert receipts(path) == []


def test_replayed_conflicting_outbox_id_does_not_checkpoint(tmp_path):
    path = tmp_path / "inbox.sqlite"
    inbox = AlertInbox(path)
    commits = []
    original = event()
    receive_record(inbox, original, commits.append)
    with pytest.raises(InvalidAlert, match="reused"):
        receive_record(inbox, event(1, report_id="different-report"), commits.append)
    assert commits == [original]
    assert receipts(path) == [("outbox-1", "report-1", 0)]


def test_checkpoint_failure_can_retry_without_duplicating_receipt(tmp_path):
    path = tmp_path / "inbox.sqlite"
    inbox = AlertInbox(path)

    def fail_checkpoint(_):
        raise RuntimeError("broker unavailable")

    original = event()
    with pytest.raises(RuntimeError, match="broker unavailable"):
        receive_record(inbox, original, fail_checkpoint)
    assert receipts(path) == [("outbox-1", "report-1", 0)]
    commits = []
    assert receive_record(AlertInbox(path), original, commits.append) is False
    assert commits == [original]
