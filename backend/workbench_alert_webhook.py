"""Opt-in Kafka delivery of approved alerts to one signed webhook route."""

import argparse
import hashlib
import hmac
import json
import os
import re
import ssl
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from time import monotonic, sleep, time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from app.workbench_db import Database
from app.workbench_identity import WORKSPACE_ID
from workbench_alert_inbox import AlertNotice, BrokerRecord, InvalidAlert

_ROUTE_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_LEASE_SECONDS = 30
_MAX_ACK_BYTES = 16_384
_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_webhook_deliveries (
    workspace_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    outbox_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    destination_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL,
    lease_token TEXT,
    lease_until REAL,
    retry_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    http_status INTEGER,
    sent_at TEXT,
    PRIMARY KEY (workspace_id, recipient, outbox_id)
);
CREATE TABLE IF NOT EXISTS wb_webhook_retries (
    retry_id INTEGER PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    outbox_id TEXT NOT NULL,
    attempts_before_retry INTEGER NOT NULL,
    last_error TEXT,
    http_status INTEGER,
    retried_at TEXT NOT NULL
);
"""


class DeliveryStopped(RuntimeError):
    """Keep the Kafka position for operator inspection after a delivery failure."""


class RejectedDelivery(RuntimeError):
    def __init__(self, reason: str, *, retryable: bool, status: int | None = None) -> None:
        super().__init__(reason)
        self.retryable = retryable
        self.status = status


def webhook_url(value: str, *, allow_loopback_http: bool) -> str:
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        raise ValueError("Webhook URL has an invalid host or port") from None
    if not url.hostname or url.username is not None or url.fragment or any(c.isspace() or c == "\\" for c in value):
        raise ValueError("Webhook URL must be an absolute configured endpoint")
    if url.scheme == "https":
        return value
    if url.scheme == "http" and allow_loopback_http:
        try:
            if ip_address(url.hostname).is_loopback:
                return value
        except ValueError:
            pass
    raise ValueError("Webhook requires HTTPS or explicitly allowed literal loopback HTTP")


@dataclass(frozen=True)
class Claim:
    state: str
    attempts: int
    token: str | None = None
    delay: float = 0


class DeliveryStore:
    def __init__(self, path: str | Path) -> None:
        self._db = Database(path)
        self._db.initialize(_SCHEMA, "", sqlite_wal=False)

    def requeue_failed(self, key: tuple[str, str, str], destination_hash: str, *, retried_at: str) -> bool:
        """Reset a failed delivery so the consumer can handle its held Kafka record."""
        with self._db.connection(write=True) as connection:
            failed = connection.execute(
                """
                SELECT attempts, last_error, http_status FROM wb_webhook_deliveries
                WHERE workspace_id=? AND recipient=? AND outbox_id=? AND destination_hash=? AND state='failed'
                """,
                (*key, destination_hash),
            ).fetchone()
            if failed is None:
                return False
            connection.execute(
                """
                INSERT INTO wb_webhook_retries (workspace_id, recipient, outbox_id, attempts_before_retry,
                    last_error, http_status, retried_at) VALUES (?,?,?,?,?,?,?)
                """,
                (*key, failed["attempts"], failed["last_error"], failed["http_status"], retried_at),
            )
            connection.execute(
                """
                UPDATE wb_webhook_deliveries SET state='pending', attempts=0, retry_at=0,
                    last_error=NULL, http_status=NULL, lease_token=NULL, lease_until=NULL
                WHERE workspace_id=? AND recipient=? AND outbox_id=?
                """,
                key,
            )
            return True

    def claim(self, key, payload_hash, destination_hash, *, now, max_attempts) -> Claim:
        with self._db.connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM wb_webhook_deliveries WHERE workspace_id=? AND recipient=? AND outbox_id=?", key,
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO wb_webhook_deliveries (workspace_id, recipient, outbox_id,
                        payload_hash, destination_hash, state, attempts) VALUES (?,?,?,?,?,'pending',0)
                    """,
                    (*key, payload_hash, destination_hash),
                )
                attempts = 0
            else:
                if (row["payload_hash"], row["destination_hash"]) != (payload_hash, destination_hash):
                    raise DeliveryStopped("Webhook route or alert payload changed for an existing outbox ID")
                attempts = row["attempts"]
                if row["state"] in {"sent", "failed"}:
                    return Claim(row["state"], attempts)
                delay = max(row["retry_at"], row["lease_until"] or 0) - now
                if delay > 0:
                    return Claim("waiting", attempts, delay=delay)
            if attempts >= max_attempts:
                connection.execute(
                    """
                    UPDATE wb_webhook_deliveries
                    SET state='failed', lease_token=NULL, lease_until=NULL, last_error='attempt_limit'
                    WHERE workspace_id=? AND recipient=? AND outbox_id=?
                    """,
                    key,
                )
                return Claim("failed", attempts)
            token = uuid4().hex
            connection.execute(
                """
                UPDATE wb_webhook_deliveries
                SET attempts=?, lease_token=?, lease_until=?
                WHERE workspace_id=? AND recipient=? AND outbox_id=?
                """,
                (attempts + 1, token, now + _LEASE_SECONDS, *key),
            )
            return Claim("claimed", attempts + 1, token)

    def finish(self, key, token, *, state, retry_at=0, reason=None, status=None, sent_at=None):
        with self._db.connection(write=True) as connection:
            updated = connection.execute(
                """
                UPDATE wb_webhook_deliveries SET state=?, retry_at=?, last_error=?, http_status=?, sent_at=?,
                    lease_token=NULL, lease_until=NULL
                WHERE workspace_id=? AND recipient=? AND outbox_id=? AND lease_token=?
                """,
                (state, retry_at, reason, status, sent_at, *key, token),
            )
            if updated.rowcount != 1:
                raise DeliveryStopped("Webhook delivery lease was no longer current")


def send_notice(client, url, body, outbox_id, *, secret, timestamp) -> int:
    signature = hmac.new(secret, timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json", "Accept": "application/json", "Accept-Encoding": "identity",
        "Idempotency-Key": outbox_id,
        "X-Shangyu-Timestamp": timestamp, "X-Shangyu-Signature": f"sha256={signature}",
    }
    deadline = monotonic() + 8
    try:
        with client.stream("POST", url, content=body, headers=headers, follow_redirects=False, timeout=4) as response:
            status = response.status_code
            if status in {408, 425, 429} or 500 <= status < 600:
                raise RejectedDelivery("retryable_status", retryable=True, status=status)
            if not response.is_success:
                raise RejectedDelivery("permanent_status", retryable=False, status=status)
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=4096):
                if monotonic() >= deadline:
                    raise RejectedDelivery("ack_timeout", retryable=True, status=status)
                if len(content) + len(chunk) > _MAX_ACK_BYTES:
                    raise RejectedDelivery("invalid_ack", retryable=False, status=status)
                content.extend(chunk)
    except httpx.TransportError:
        raise RejectedDelivery("transport_error", retryable=True) from None
    except httpx.DecodingError:
        raise RejectedDelivery("invalid_ack", retryable=False) from None

    try:
        acknowledgement = json.loads(content)
    except (UnicodeError, ValueError, RecursionError):
        acknowledgement = None
    if (
        not isinstance(acknowledgement, dict) or acknowledgement.get("accepted") is not True
        or acknowledgement.get("outbox_id") != outbox_id
    ):
        raise RejectedDelivery("invalid_ack", retryable=False, status=status)
    return status


class WebhookDelivery:
    def __init__(
        self, store: DeliveryStore, client: httpx.Client, *, url: str, secret: str,
        workspace_id: str, recipient: str, max_attempts: int = 3, allow_loopback_http: bool = False,
        clock: Callable[[], float] = time, wait: Callable[[float], None] = sleep,
    ) -> None:
        self._store = store
        self._client = client
        self._url = webhook_url(url, allow_loopback_http=allow_loopback_http)
        if not secret or not WORKSPACE_ID.fullmatch(workspace_id) or not _ROUTE_NAME.fullmatch(recipient):
            raise ValueError("Configure the webhook secret and valid workspace and recipient IDs")
        if not 1 <= max_attempts <= 5:
            raise ValueError("Webhook delivery attempts must be between 1 and 5")
        self._secret = secret.encode("utf-8")
        self._workspace_id = workspace_id
        self._recipient = recipient
        self._max_attempts = max_attempts
        self._clock = clock
        self._wait = wait
        self._destination_hash = hashlib.sha256(self._url.encode("utf-8")).hexdigest()

    def receive(self, record: BrokerRecord, commit: Callable[[BrokerRecord], None]) -> str:
        notice = AlertNotice.from_record(record)
        event = json.loads(record.value)
        workspace_id = event.get("workspace_id")
        if "workspace_id" in event and (not isinstance(workspace_id, str) or not WORKSPACE_ID.fullmatch(workspace_id)):
            raise InvalidAlert("Alert workspace ID is invalid")
        if workspace_id != self._workspace_id:
            commit(record)
            return "skipped"
        body = json.dumps({
            **asdict(notice), "event_type": "report.alert-approved.v1",
            "workspace_id": workspace_id, "recipient": self._recipient,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        result = self._deliver(notice.outbox_id, body)
        commit(record)
        return result

    def _deliver(self, outbox_id: str, body: bytes) -> str:
        key = (self._workspace_id, self._recipient, outbox_id)
        payload_hash = hashlib.sha256(body).hexdigest()
        while True:
            claim = self._store.claim(
                key, payload_hash, self._destination_hash, now=self._clock(), max_attempts=self._max_attempts,
            )
            if claim.state == "sent":
                return "replayed"
            if claim.state == "failed":
                raise DeliveryStopped("The webhook delivery is already marked failed")
            if claim.state == "waiting":
                self._wait(min(claim.delay, _LEASE_SECONDS))
                continue
            try:
                status = send_notice(
                    self._client, self._url, body, outbox_id, secret=self._secret, timestamp=str(int(self._clock())),
                )
            except RejectedDelivery as error:
                retry = error.retryable and claim.attempts < self._max_attempts
                self._store.finish(
                    key, claim.token, state="pending" if retry else "failed",
                    retry_at=self._clock() + min(2 ** (claim.attempts - 1), 8) if retry else 0,
                    reason=str(error), status=error.status,
                )
                if not retry:
                    raise DeliveryStopped("Webhook delivery did not receive an accepted acknowledgement") from None
            else:
                self._store.finish(
                    key, claim.token, state="sent", status=status,
                    sent_at=datetime.fromtimestamp(self._clock(), UTC).isoformat(),
                )
                return "sent"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument("--once", action="store_true")
    stop.add_argument("--max-records", type=int)
    stop.add_argument("--retry-outbox", metavar="OUTBOX_ID", help="Requeue one failed delivery for the configured route")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--poll-timeout-ms", type=int, default=15_000)
    args = parser.parse_args()
    if (args.max_records is not None and args.max_records < 1) or args.poll_timeout_ms < 1:
        parser.error("Record limit and poll timeout must be positive")
    bootstrap = os.getenv("SHANGYU_KAFKA_BOOTSTRAP_SERVERS")
    url = os.getenv("SHANGYU_ALERT_WEBHOOK_URL")
    secret = os.getenv("SHANGYU_ALERT_WEBHOOK_SECRET")
    workspace = os.getenv("SHANGYU_ALERT_WEBHOOK_WORKSPACE_ID")
    recipient = os.getenv("SHANGYU_ALERT_WEBHOOK_RECIPIENT")
    receipt_path = os.getenv("SHANGYU_ALERT_WEBHOOK_DB_PATH")
    if not all((bootstrap, url, secret, workspace, recipient, receipt_path)):
        parser.error("Configure Kafka, webhook URL, secret, workspace, recipient and receipt database")

    allow_loopback = os.getenv("SHANGYU_ALERT_WEBHOOK_ALLOW_LOOPBACK_HTTP") == "1"
    if args.retry_outbox is not None:
        if not _ROUTE_NAME.fullmatch(args.retry_outbox):
            parser.error("Invalid alert outbox ID")
        try:
            destination = webhook_url(url, allow_loopback_http=allow_loopback)
        except ValueError as error:
            parser.error(str(error))
        store = DeliveryStore(receipt_path)
        if not store.requeue_failed(
            (workspace, recipient, args.retry_outbox), hashlib.sha256(destination.encode("utf-8")).hexdigest(),
            retried_at=datetime.now(UTC).isoformat(),
        ):
            parser.error("No failed delivery for this outbox ID and configured route")
        print("Failed delivery requeued for the configured route.")
        return

    from app.workbench_kafka import kafka_connection_options
    from kafka import KafkaConsumer, OffsetAndMetadata, TopicPartition

    route_hash = hashlib.sha256(f"{workspace}:{recipient}".encode()).hexdigest()[:16]
    topic = os.getenv("SHANGYU_KAFKA_TOPIC", "shangyu.report-alerts.v1")
    group = os.getenv("SHANGYU_ALERT_WEBHOOK_GROUP_ID") or f"shangyu-webhook-{route_hash}"
    ca_file = os.getenv("SHANGYU_ALERT_WEBHOOK_CA_FILE")
    try:
        tls = ssl.create_default_context(cafile=ca_file) if ca_file else True
        broker_options = kafka_connection_options()
    except OSError:
        parser.error("Could not load the configured CA file")
    except ValueError as error:
        parser.error(str(error))
    with httpx.Client(verify=tls, trust_env=False, follow_redirects=False) as client:
        try:
            delivery = WebhookDelivery(
                DeliveryStore(receipt_path), client, url=url, secret=secret, workspace_id=workspace, recipient=recipient,
                max_attempts=args.max_attempts, allow_loopback_http=allow_loopback,
            )
        except ValueError as error:
            parser.error(str(error))
        consumer = KafkaConsumer(
            topic, bootstrap_servers=bootstrap, group_id=group, enable_auto_commit=False,
            auto_offset_reset="earliest", bootstrap_timeout_ms=10_000, **broker_options,
        )

        def commit(record: BrokerRecord) -> None:
            partition = TopicPartition(record.topic, record.partition)
            consumer.commit({partition: OffsetAndMetadata(record.offset + 1, "", -1)})

        limit = 1 if args.once else args.max_records
        count = 0
        try:
            while limit is None or count < limit:
                batches = consumer.poll(timeout_ms=args.poll_timeout_ms, max_records=1)
                if limit is not None and not batches:
                    raise SystemExit("No webhook event before the poll timeout")
                for batch in batches.values():
                    for record in batch:
                        delivery.receive(record, commit)
                        count += 1
        except (DeliveryStopped, InvalidAlert) as error:
            raise SystemExit(f"Webhook consumption stopped with the offset held. {error}") from None
        finally:
            consumer.close(autocommit=False)


if __name__ == "__main__":
    main()
