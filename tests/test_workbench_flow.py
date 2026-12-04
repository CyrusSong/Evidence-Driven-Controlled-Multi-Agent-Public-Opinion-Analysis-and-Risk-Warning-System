import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from app.workbench import core_bridge
from app.workbench.core_bridge import LegacyResearchRunner
from app.workbench.domain import AnalysisResult, Finding
from app.workbench.router import create_router
from app.workbench.service import WorkbenchService
from app.workbench_db import Database
from workbench_alert_relay import AlertRelay
from workbench_worker import run_worker

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "cpsc_powerbank_seed.json"
PREFIX = "/api/workbench"


@dataclass
class Actor:
    user_id: str
    workspace_id: str
    role: str


def identity(x_test_profile: str = Header("analyst")) -> Actor:
    return {
        "analyst": Actor("local-analyst", "team", "analyst"),
        "reviewer": Actor("local-reviewer", "team", "reviewer"),
        "outsider": Actor("other-analyst", "other-team", "analyst"),
    }[x_test_profile]


def client_for(tmp_path: Path, run_analysis=None) -> TestClient:
    app = FastAPI()
    app.include_router(create_router(
        db_path=tmp_path / "workbench.sqlite3", fixture_path=FIXTURE,
        resolve_identity=identity, run_analysis=run_analysis,
    ))
    return TestClient(app)


def create_event(client, subject="Anker A1263", end="2025-06-13"):
    response = client.post(PREFIX + "/events", json={
        "subject": subject, "theme": "电池安全", "window_start": "2019-01-01", "window_end": end,
    })
    assert response.status_code == 200, response.text
    return response.json()


def run_event(client, event_id, request_id):
    response = client.post(PREFIX + f"/events/{event_id}/research", json={"request_id": request_id})
    assert response.status_code == 202, response.text
    return client.get(PREFIX + f"/jobs/{response.json()['job_id']}").json()


def test_replay_evidence_versions_and_review(tmp_path):
    client = client_for(tmp_path)
    assert client.post(PREFIX + "/imports/fixture").json() == {"inserted": 12, "duplicates": 0}
    assert client.post(PREFIX + "/imports/fixture").json() == {"inserted": 0, "duplicates": 12}
    older = create_event(client, end="2024-10-18")
    older_job = run_event(client, older["event_id"], "before-recall")
    older_report = client.get(PREFIX + f"/reports/{older_job['report_id']}").json()
    assert older_report["risk"]["public_incident_count"] == 2
    assert older_report["risk"]["official_notice_count"] == 0
    assert {row["source_record_id"] for row in older_report["evidence"]} == {
        "20190604-FDEFD-1878450", "20240617-4480B-2147338557",
    }

    event = create_event(client)
    assert create_event(client)["event_id"] == event["event_id"]
    first = run_event(client, event["event_id"], "same-request")
    repeat = run_event(client, event["event_id"], "same-request")
    second = run_event(client, event["event_id"], "second-request")
    assert first["status"] == "completed" and repeat["job_id"] == first["job_id"]
    detail = client.get(PREFIX + f"/events/{event['event_id']}").json()
    assert detail["current_report_id"] == second["report_id"]
    assert [version["version"] for version in detail["report_versions"]] == [2, 1]

    second_path = PREFIX + f"/reports/{second['report_id']}"
    report = client.get(second_path).json()
    assert report["risk"]["official_notice_count"] == 1
    assert report["mode"] == "offline_fixture"
    assert all(item["evidence_ids"][0] in {e["evidence_id"] for e in report["evidence"]} for item in report["findings"])
    assert client.get(PREFIX + "/alerts").json() == {"alerts": []}

    review = {"decision": "approve", "reason": "证据已逐条核对"}
    reviewer = {"X-Test-Profile": "reviewer"}
    assert client.post(second_path + "/review", json=review).status_code == 403
    assert client.post(PREFIX + f"/reports/{first['report_id']}/review", json=review, headers=reviewer).status_code == 409
    def approve():
        return client.post(second_path + "/review", json=review, headers=reviewer)

    with ThreadPoolExecutor(max_workers=2) as executor:
        approvals = [executor.submit(approve), executor.submit(approve)]
        accepted = [approval.result(timeout=10) for approval in approvals]
    assert all(response.status_code == 200 for response in accepted)
    assert all(response.json()["reviewed_by"] == "local-reviewer" for response in accepted)
    assert all(response.json()["status"] == "approved" for response in accepted)
    alerts = client.get(PREFIX + "/alerts").json()["alerts"]
    assert len(alerts) == 1 and alerts[0]["report_id"] == second["report_id"]

    outsider = {"X-Test-Profile": "outsider"}
    assert client.get(second_path, headers=outsider).status_code == 404
    assert client.get(PREFIX + f"/jobs/{second['job_id']}", headers=outsider).status_code == 404
    assert client.get(PREFIX + "/alerts", headers=outsider).json() == {"alerts": []}
    assert client_for(tmp_path).get(second_path).json()["reviewed_by"] == "local-reviewer"


def test_authorized_import_validation_dedup_and_snapshot(tmp_path):
    client = client_for(tmp_path)
    service = WorkbenchService(db_path=tmp_path / "workbench.sqlite3", fixture_path=FIXTURE)
    event = create_event(client, subject="Example A0")
    queued = service.enqueue_job("team", "local-analyst", event["event_id"], "frozen")
    document = {
        "source_type": "authorized_document", "source_record_id": "test-1",
        "source_url": "https://example.com/first", "published_at": "2025-01-03",
        "brand": "Example", "models": ["A0"], "theme": "电池安全", "text": "授权样本。",
    }
    payload = {"format": "json", "content": json.dumps([document]), "authorized": False}
    assert client.post(PREFIX + "/imports", json=payload).status_code == 422
    payload["authorized"] = True
    bad_docs = [document, {**document, "source_url": "javascript:invalid"}]
    assert client.post(PREFIX + "/imports", json={**payload, "content": json.dumps(bad_docs)}).status_code == 422
    assert client.get(PREFIX + "/documents").json() == {"documents": []}
    assert client.post(PREFIX + "/imports", json=payload).json() == {"inserted": 1, "duplicates": 0}

    doc_copy = {**document, "source_record_id": "test-2", "source_url": "https://example.com/repost"}
    csv_data = (
        "source_type,source_record_id,source_url,published_at,brand,models,theme,text\n"
        + ",".join([doc_copy["source_type"], doc_copy["source_record_id"], doc_copy["source_url"],
                    doc_copy["published_at"], doc_copy["brand"], "A0", doc_copy["theme"], doc_copy["text"]])
    )
    csv_payload = {"format": "csv", "content": csv_data, "authorized": True}
    assert client.post(PREFIX + "/imports", json=csv_payload).json() == {"inserted": 0, "duplicates": 1}

    service.run_job("team", queued["job_id"])
    first = service.get_job("team", queued["job_id"])
    assert service.get_report("team", first["report_id"])["evidence"] == []
    second = run_event(client, event["event_id"], "new")
    path = PREFIX + f"/reports/{second['report_id']}"
    assert len(client.get(path).json()["evidence"]) == 1
    reason = {"decision": "reject", "reason": "需要补证"}
    assert client.post(path + "/review", json=reason, headers={"X-Test-Profile": "reviewer"}).json()["status"] == "rejected"
    assert client.get(PREFIX + "/alerts").json() == {"alerts": []}


def test_runner_citation_gate_and_recovery(tmp_path):
    def invalid_citation(_):
        return AnalysisResult(
            summary="Example", findings=[Finding(text="unsupported", evidence_ids=["outside"])],
            verdict="Example", mode="test",
        )

    client = client_for(tmp_path, run_analysis=invalid_citation)
    client.post(PREFIX + "/imports/fixture")
    event = create_event(client)
    job = run_event(client, event["event_id"], "retry")
    assert job["status"] == "failed" and job["report_id"] is None

    restarted = client_for(tmp_path)
    assert restarted.post(PREFIX + f"/jobs/{job['job_id']}/run").status_code == 202
    completed = restarted.get(PREFIX + f"/jobs/{job['job_id']}").json()
    assert completed["status"] == "completed" and completed["snapshot_id"] == job["snapshot_id"]
    assert restarted.get(PREFIX + f"/reports/{completed['report_id']}").json()["version"] == 1


def test_monitor_creates_and_reuses_researchable_events_with_date_cutoff(tmp_path):
    client = client_for(tmp_path)
    client.post(PREFIX + "/imports/fixture")
    path = PREFIX + "/monitor/run"
    scope = {"window_start": "2019-01-01", "window_end": "2024-10-18"}
    first = client.post(path, json=scope)
    assert first.status_code == 200
    result = first.json()
    assert result["scanned_documents"] == 3
    assert result["scanned_groups"] == 4
    assert result["created"] == 4 and result["existing"] == 0
    events = {item["subject"]: item for item in result["events"]}
    assert set(events) == {"Anker A1263", "Anker A1642", "Anker A1647", "Anker A1652"}
    event = events["Anker A1263"]
    assert event["risk"]["level"] == "medium" and event["risk"]["official_notice_count"] == 0
    assert event["current_report_id"] is None and event["report_versions"] == []

    response = client.post(path, json={**scope, "subject": "a1263", "theme": "起火"}).json()
    assert response["created"] == 0 and response["existing"] == 1
    assert response["events"][0]["event_id"] == event["event_id"]
    assert client.get(PREFIX + "/alerts").json() == {"alerts": []}

    job = run_event(client, event["event_id"], "monitor-research")
    report = client.get(PREFIX + f"/reports/{job['report_id']}").json()
    assert report["risk"] == event["risk"] and report["status"] == "pending_review"
    assert client.get(PREFIX + "/alerts").json() == {"alerts": []}

    future_scope = {**scope, "subject": "Anker A1263", "window_end": "2025-06-13"}
    future = client.post(path, json=future_scope).json()
    assert future["events"][0]["risk"]["official_notice_count"] == 1
    assert future["events"][0]["event_id"] != event["event_id"]
    assert client.post(path, json=scope, headers={"X-Test-Profile": "outsider"}).json()["events"] == []

    wrong_topic = {**future_scope, "theme": "无关联主题"}
    assert client.post(path, json=wrong_topic).json()["events"] == []
    reversed_dates = {**scope, "window_end": "2018-12-31"}
    assert client.post(path, json=reversed_dates).status_code == 422


def test_core_bridge_keeps_supplement_outside_evidence_snapshot(tmp_path):
    waits = []
    responses = iter([
        ("POST", "/api/research", 200, {"task_id": "legacy-task"}),
        *([("GET", "/api/report/status", 200, {"prepared": False})] * 5),
        ("GET", "/api/report/status", 200, {"prepared": True}),
        *([("GET", "/api/research/results", None, None)] * 5),
        ("GET", "/api/research/results", 200, {"results": {"insight": "内部结果", "media": "公开材料"}}),
        ("GET", "/api/host/discussion", 200, {"discussion_records": [{}]}),
        ("POST", "/api/report/generate", 200, {"generation_id": "legacy-report"}),
        *([("GET", "/api/report/download/legacy-report/md", 409, {"detail": "报告尚未完成"})] * 3),
        ("GET", "/api/report/download/legacy-report/md", 200, "# 独立补查材料"),
    ])

    def respond(request):
        method, path, status, body = next(responses)
        assert (request.method, request.url.path) == (method, path)
        if path == "/api/research":
            assert "Anker A1263" in json.loads(request.content)["query"]
            assert "20190604-FDEFD-1878450" not in request.content.decode()
        if status is None:
            raise httpx.ReadError("Temporary legacy connection failure", request=request)
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    runner = LegacyResearchRunner("http://core.internal", transport=httpx.MockTransport(respond), sleep=waits.append)
    client = client_for(tmp_path, run_analysis=runner)
    client.post(PREFIX + "/imports/fixture")
    event = create_event(client)
    job = run_event(client, event["event_id"], "connected")
    assert job["status"] == "completed"
    report = client.get(PREFIX + f"/reports/{job['report_id']}").json()
    assert report["mode"] == "original_core_supplement"
    assert report["core_artifacts"]["evidence_scope"] == "unverified_supplement"
    assert report["core_artifacts"]["markdown"] == "# 独立补查材料"
    assert all("独立补查材料" not in finding["text"] for finding in report["findings"])
    assert next(responses, None) is None
    assert waits == [1, 2, 4, 5, 5] + [1, 2, 4, 5, 5] + [1, 2, 4]


def test_core_bridge_stops_when_legacy_reports_actual_failure(tmp_path):
    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/api/research":
            return httpx.Response(200, json={"task_id": "legacy-task"})
        return httpx.Response(500, json={"detail": "Core failure"})

    runner = LegacyResearchRunner("http://core.internal", transport=httpx.MockTransport(respond))
    client = client_for(tmp_path, run_analysis=runner)
    event = create_event(client)
    job = run_event(client, event["event_id"], "core-error")
    assert job["status"] == "failed" and job["report_id"] is None
    assert requests == ["/api/research", "/api/report/status"]


def test_core_bridge_timeout_saves_frozen_evidence_for_review(tmp_path, monkeypatch):
    elapsed = 0.0
    requests = []
    monkeypatch.setattr(core_bridge, "time", SimpleNamespace(monotonic=lambda: elapsed))

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def respond(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/research":
            return httpx.Response(200, json={"task_id": "legacy-task"})
        return httpx.Response(200, json={"prepared": False})

    runner = LegacyResearchRunner(
        "http://core.internal", timeout_seconds=0.5, transport=httpx.MockTransport(respond), sleep=advance,
    )
    client = client_for(tmp_path, run_analysis=runner)
    client.post(PREFIX + "/imports/fixture")
    event = create_event(client)
    job = run_event(client, event["event_id"], "core-timeout")
    assert job["status"] == "completed"
    report = client.get(PREFIX + f"/reports/{job['report_id']}").json()
    assert report["mode"] == "frozen_evidence_only"
    assert "原引擎补查未在时限内完成" in report["summary"]
    assert report.get("core_artifacts") is None
    assert report["snapshot_id"] == job["snapshot_id"]
    evidence_ids = {item["evidence_id"] for item in report["evidence"]}
    assert evidence_ids and report["findings"]
    assert all(set(finding["evidence_ids"]) <= evidence_ids for finding in report["findings"])
    assert report["risk"]["level"] == "high" and report["status"] == "pending_review"
    assert client.get(PREFIX + "/alerts").json() == {"alerts": []}
    assert requests == [("POST", "/api/research"), ("GET", "/api/report/status")]


def test_standalone_worker_recovers_expired_lease(tmp_path):
    db_path = tmp_path / "workbench.sqlite3"
    api = WorkbenchService(db_path=db_path, fixture_path=FIXTURE)
    api.import_fixture("team", "local-analyst")
    event = create_event(client_for(tmp_path))
    job = api.enqueue_job("team", "local-analyst", event["event_id"], "queued")
    with Database(db_path).connection(write=True) as conn:
        conn.execute(
            "UPDATE wb_jobs SET status='running', lease_token=?, lease_until=? WHERE job_id=?",
            ("expired-lease", 1, job["job_id"]),
        )

    snapshots = []

    class TestBroker:
        async def publish(self, workspace_id, job_id, snapshot):
            snapshots.append((workspace_id, job_id, snapshot["status"]))

        async def close(self):
            pass

    worker = WorkbenchService(db_path=db_path, fixture_path=FIXTURE)
    anyio.run(partial(run_worker, worker, TestBroker(), once=True))
    assert api.get_job("team", job["job_id"])["status"] == "completed"
    assert snapshots == [("team", job["job_id"], status) for status in ("running", "completed")]


def test_alert_relay_requires_confirmation_and_reuses_event_key(tmp_path):
    client = client_for(tmp_path)
    client.post(PREFIX + "/imports/fixture")
    event = create_event(client)
    job = run_event(client, event["event_id"], "report-for-alert")
    assert client.post(
        PREFIX + f"/reports/{job['report_id']}/review",
        headers={"X-Test-Profile": "reviewer"}, json={"decision": "approve", "reason": "已核对"},
    ).status_code == 200

    database = Database(tmp_path / "workbench.sqlite3")
    now = [100.0]
    calls = []

    def rejected(key, event):
        calls.append((key, event))
        raise TimeoutError

    relay = AlertRelay(database, clock=lambda: now[0])
    assert relay.step(rejected)
    assert client.get(PREFIX + "/alerts").json()["alerts"][0]["status"] == "pending"
    assert not relay.step(rejected)

    def confirmed(key, event):
        assert client.get(PREFIX + "/alerts").json()["alerts"][0]["status"] == "pending"
        calls.append((key, event))

    now[0] += 2
    restarted = AlertRelay(database, clock=lambda: now[0])
    assert restarted.step(confirmed)
    alert = client.get(PREFIX + "/alerts").json()["alerts"][0]
    assert alert["status"] == "published" and calls[0] == calls[1]
    assert calls[0][0] == alert["alert_id"]
    assert not restarted.step(confirmed)
