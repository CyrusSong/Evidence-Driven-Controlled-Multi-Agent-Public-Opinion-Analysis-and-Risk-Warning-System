from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

from app import progress
from app.workbench.alerts import AlertReceiptReader
from app.workbench_db import Database
from workbench_alert_inbox import AlertInbox, AlertNotice
from workbench_alert_relay import AlertRelay
from workbench_alert_webhook import DeliveryStore
from workbench_main import create_app

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "cpsc_powerbank_seed.json"
PREFIX = "/api/workbench"
ANALYST = {"Authorization": "Bearer test-operations-analyst"}
REVIEWER = {"Authorization": "Bearer test-operations-reviewer"}


def app_for(tmp_path, receipts=None, *, schedule_inline=True):
    return create_app(
        state_dir=tmp_path, fixture_path=FIXTURE,
        analyst_token="test-operations-analyst", reviewer_token="test-operations-reviewer",
        alert_receipts=receipts, schedule_inline=schedule_inline,
    )


def schedule(client):
    event = client.post(PREFIX + "/events", headers=ANALYST, json={
        "subject": "Anker A1263", "theme": "电池安全",
        "window_start": "2019-01-01", "window_end": "2025-06-13",
    }).json()
    return client.post(PREFIX + f"/events/{event['event_id']}/research", headers=ANALYST, json={
        "request_id": "operations-test",
    }).raise_for_status().json()["job_id"]


def test_alert_reports_ack_and_matching_durable_inbox(tmp_path):
    receipt_path = tmp_path / "inbox.sqlite3"
    reader = AlertReceiptReader(receipt_path, channel="local_inbox", topic="valid-topic")
    with TestClient(app_for(tmp_path, reader)) as client:
        client.post(PREFIX + "/imports/fixture", headers=ANALYST).raise_for_status()
        job_id = schedule(client)
        report_id = client.get(PREFIX + f"/jobs/{job_id}", headers=ANALYST).json()["report_id"]
        client.post(PREFIX + f"/reports/{report_id}/review", headers=REVIEWER, json={
            "decision": "approve", "reason": "test receipt visibility",
        }).raise_for_status()

        def alert():
            return client.get(PREFIX + "/alerts", headers=ANALYST).raise_for_status().json()["alerts"][0]

        assert alert()["broker"]["state"] == "pending"
        assert alert()["delivery"] is None
        database = Database(tmp_path / "workbench.sqlite3")
        tick = [100]
        relay = AlertRelay(database, clock=lambda: tick[0])

        def unavailable(*_args):
            raise TimeoutError

        assert relay.step(unavailable)
        assert alert()["broker"]["last_error"] == "TimeoutError"
        assert alert()["broker"]["attempts"] == 1
        messages = []
        tick[0] += 3
        assert relay.step(lambda _key, message: messages.append(message))
        assert alert()["broker"]["state"] == "published"
        assert alert()["broker"]["attempts"] == 2
        assert alert()["delivery"]["state"] == "awaiting_receipt"
        notice = AlertNotice(**{field: messages[0][field] for field in AlertNotice.__dataclass_fields__})
        inbox = AlertInbox(receipt_path)
        assert inbox.record(notice, topic="valid-topic", partition=0, offset=0)
        assert alert()["delivery"]["state"] == "received"
        assert alert()["delivery"]["received_at"]
        assert client.get(PREFIX + "/operations", headers=ANALYST).json()["retried_outbox_records"] == 1
        assert client.get(PREFIX + "/alerts").status_code == 401


def test_webhook_receipt_requires_matching_workspace_and_recipient(tmp_path):
    receipt_path = tmp_path / "webhook.sqlite3"
    store = DeliveryStore(receipt_path)
    key = ("team-a", "correct-recipient", "outbox-1")
    claim = store.claim(key, "body-hash", "destination-hash", now=100, max_attempts=3)
    store.finish(key, claim.token, state="failed", reason="permanent_status", status=400)
    alerts = [{"alert_id": "outbox-1", "status": "published", "delivery": None}]
    reader = AlertReceiptReader(receipt_path, channel="webhook", workspace_id="team-a", recipient="correct-recipient")
    reader.apply("team-b", alerts)
    assert alerts[0]["delivery"] is None
    reader.apply("team-a", alerts)
    assert alerts[0]["delivery"] == {
        "channel": "webhook", "state": "failed", "attempts": 1, "received_at": None,
        "last_error": "permanent_status", "http_status": 400,
    }
    AlertReceiptReader(receipt_path, channel="webhook", workspace_id="team-a", recipient="other").apply("team-a", alerts)
    assert alerts[0]["delivery"]["state"] == "awaiting_receipt"


def test_readiness_and_existing_health_probe_are_distinct(tmp_path):
    with TestClient(app_for(tmp_path, schedule_inline=False)) as client:
        assert client.get("/ready").json() == {"status": "ok", "database": "ok", "progress": "disabled"}
        schedule(client)
        operations = client.get(PREFIX + "/operations", headers=ANALYST).raise_for_status().json()
        assert operations["jobs"]["queued"] == 1
        assert operations["oldest_queued_seconds"] >= 0
        assert client.get(PREFIX + "/operations").status_code == 401
        with Database(tmp_path / "workbench.sqlite3").connection(write=True) as connection:
            connection.execute("DROP TABLE wb_jobs")
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503


def test_redis_publish_backoff_caps_and_resets(monkeypatch):
    now = [1.0]
    attempted = []
    failing = [True]

    async def publish(*_args, **_kwargs):
        attempted.append(now[0])
        if failing[0]:
            raise ConnectionError

    monkeypatch.setattr(progress, "monotonic", lambda: now[0])
    monkeypatch.setattr(progress, "uniform", lambda delay_min, delay_max: delay_max)

    async def run():
        broker = progress.ProgressBroker(None)
        broker._client = SimpleNamespace(xadd=publish)
        for delay in (3, 6, 12, 24, 30, 30):
            assert not await broker.publish("workspace", "job", {})
            now[0] += delay - 0.5
            assert not await broker.publish("workspace", "job", {})
            now[0] += 0.5
        failing[0] = False
        assert await broker.publish("workspace", "job", {})
        failing[0] = True
        assert not await broker.publish("workspace", "job", {})
        assert broker._publish_retry_at - now[0] == 3

    anyio.run(run)
    assert len(attempted) == 8
