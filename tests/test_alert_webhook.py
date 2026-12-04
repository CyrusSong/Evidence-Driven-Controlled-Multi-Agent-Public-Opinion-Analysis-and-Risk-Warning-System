import hashlib
import hmac
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass

import httpx
import pytest
from workbench_alert_inbox import InvalidAlert
from workbench_alert_webhook import (
    DeliveryStopped,
    DeliveryStore,
    WebhookDelivery,
    webhook_url,
)


@dataclass(frozen=True)
class Record:
    key: bytes
    value: bytes
    offset: int
    topic: str = "approved-report"
    partition: int = 0


def approved(offset=0, *, workspace="team-a", **fields):
    payload = {
        "outbox_id": "stable-1", "report_id": "report-1", "event_id": "event-1", "version": 1,
        "risk_level": "high", "created_at": "2026-11-21T15:00:00+00:00",
        "event_type": "report.alert-approved.v1",
    } | fields
    if workspace is not None:
        payload["workspace_id"] = workspace
    return Record(b"stable-1", json.dumps(payload).encode(), offset)


def stored(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT state, attempts, last_error, http_status, sent_at FROM wb_webhook_deliveries"
        ).fetchall()


class Clock:
    def __init__(self):
        self.now = 1_795_270_000.0
        self.waits = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay


def route(path, client, clock):
    return WebhookDelivery(
        DeliveryStore(path), client, url="https://receiver.test/alerts", secret="mock-signing-key",
        workspace_id="team-a", recipient="pilot", clock=clock, wait=clock.sleep,
    )


def test_lost_response_resends_same_signed_id_and_checkpoints_after_receipt(tmp_path):
    path = tmp_path / "delivery.sqlite3"
    clock = Clock()
    requested = []
    accepted = set()

    def receive(request):
        timestamp = request.headers["X-Shangyu-Timestamp"]
        expected = hmac.new(b"mock-signing-key", timestamp.encode() + b"." + request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Shangyu-Signature"] == f"sha256={expected}"
        payload = json.loads(request.content)
        assert payload["workspace_id"] == "team-a" and payload["recipient"] == "pilot"
        assert payload["outbox_id"] == request.headers["Idempotency-Key"] == "stable-1"
        requested.append(request.content)
        key = request.headers["Idempotency-Key"]
        if key not in accepted:
            accepted.add(key)
            raise httpx.ReadError("response lost after receiver saved it", request=request)
        return httpx.Response(200, json={"accepted": True, "outbox_id": key})

    offsets = []

    def commit(record):
        state, attempts, error, status, sent_at = stored(path)[0]
        assert (state, attempts, error, status) == ("sent", 2, None, 200) and sent_at
        offsets.append(record.offset)

    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        assert route(path, client, clock).receive(approved(), commit) == "sent"
        assert route(path, client, clock).receive(approved(1), commit) == "replayed"
    assert offsets == [0, 1] and clock.waits == [1]
    assert len(requested) == 2 and requested[0] == requested[1] and len(accepted) == 1


@pytest.mark.parametrize("first_status", [429, 503])
def test_transient_response_retries_then_persists_ack(tmp_path, first_status):
    path = tmp_path / "delivery.sqlite3"
    clock = Clock()
    outcomes = iter([
        httpx.Response(first_status), httpx.Response(202, json={"accepted": True, "outbox_id": "stable-1"}),
    ])
    offsets = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(outcomes))) as client:
        assert route(path, client, clock).receive(approved(), offsets.append) == "sent"
    assert len(offsets) == 1 and clock.waits == [1]
    assert stored(path)[0][:4] == ("sent", 2, None, 202)


@pytest.mark.parametrize(("http_status", "body", "attempts", "reason"), [
    (503, {}, 3, "retryable_status"),
    (400, {}, 1, "permanent_status"),
    (302, {}, 1, "permanent_status"),
    (200, {"accepted": True, "outbox_id": "other"}, 1, "invalid_ack"),
    (200, {"accepted": False, "outbox_id": "stable-1"}, 1, "invalid_ack"),
])
def test_failure_and_replay_hold_offset(tmp_path, http_status, body, attempts, reason):
    path = tmp_path / "delivery.sqlite3"
    clock = Clock()
    urls = []

    def receive(request):
        urls.append(str(request.url))
        return httpx.Response(http_status, json=body, headers={"Location": "https://wrong.test/redirect"})

    offsets = []
    with httpx.Client(transport=httpx.MockTransport(receive), follow_redirects=True) as client:
        with pytest.raises(DeliveryStopped):
            route(path, client, clock).receive(approved(), offsets.append)
        with pytest.raises(DeliveryStopped):
            route(path, client, clock).receive(approved(), offsets.append)
    assert not offsets and urls == ["https://receiver.test/alerts"] * attempts
    assert stored(path) == [("failed", attempts, reason, http_status, None)]


def test_other_workspaces_and_legacy_are_checkpointed_without_delivery(tmp_path):
    path = tmp_path / "delivery.sqlite3"
    clock = Clock()
    offsets = []

    def send_unexpectedly(_):
        pytest.fail("unexpected webhook request")

    with httpx.Client(transport=httpx.MockTransport(send_unexpectedly)) as client:
        delivery = route(path, client, clock)
        assert delivery.receive(approved(workspace="team.b"), offsets.append) == "skipped"
        assert delivery.receive(approved(1, workspace=None), offsets.append) == "skipped"
        with pytest.raises(InvalidAlert):
            delivery.receive(approved(2, workspace="bad workspace"), offsets.append)
        with pytest.raises(InvalidAlert):
            delivery.receive(approved(2, event_type="report.not-approved.v1"), offsets.append)
    assert [record.offset for record in offsets] == [0, 1]
    assert stored(path) == []


def test_operator_retry_preserves_route_outbox_id_and_held_offset(tmp_path):
    path = tmp_path / "receipts.sqlite3"
    clock = Clock()
    offsets = []
    attempts = []

    def respond(request):
        attempts.append(request.headers["Idempotency-Key"])
        if len(attempts) == 1:
            return httpx.Response(400)
        return httpx.Response(200, json={"accepted": True, "outbox_id": "stable-1"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        notice = approved(9)
        with pytest.raises(DeliveryStopped):
            route(path, client, clock).receive(notice, offsets.append)
        assert not offsets

        key = ("team-a", "pilot", "stable-1")
        store = DeliveryStore(path)
        destination_hash = hashlib.sha256(b"https://receiver.test/alerts").hexdigest()
        assert not store.requeue_failed(key, "other-destination", retried_at="now")
        assert store.requeue_failed(key, destination_hash, retried_at="now")
        assert not store.requeue_failed(key, destination_hash, retried_at="now")
        assert attempts == ["stable-1"] and not offsets
        assert route(path, client, clock).receive(notice, offsets.append) == "sent"
        assert route(path, client, clock).receive(notice, offsets.append) == "replayed"

    assert attempts == ["stable-1", "stable-1"] and [item.offset for item in offsets] == [9, 9]
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT attempts_before_retry, last_error, http_status FROM wb_webhook_retries"
        ).fetchall() == [(1, "permanent_status", 400)]


@pytest.mark.parametrize("value", [
    "http://192.0.2.1/webhook", "http://localhost/webhook", "/webhook", "https://name@receiver.test/alerts",
])
def test_endpoint_validation_rejects_unapproved_transport(value):
    with pytest.raises(ValueError):
        webhook_url(value, allow_loopback_http=True)


def test_explicit_loopback_http_requires_opt_in():
    endpoint = "http://127.0.0.1:8000/webhook"
    with pytest.raises(ValueError):
        webhook_url(endpoint, allow_loopback_http=False)
    assert webhook_url(endpoint, allow_loopback_http=True) == endpoint
    assert webhook_url("https://receiver.test/webhook", allow_loopback_http=False) == "https://receiver.test/webhook"
