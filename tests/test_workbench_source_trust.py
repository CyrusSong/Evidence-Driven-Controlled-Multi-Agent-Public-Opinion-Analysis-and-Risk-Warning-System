import json

from app.workbench.domain import is_verified_notice
from app.workbench.service import WorkbenchService
from app.workbench.source_sync import SourceConfig, SourceRegistry
from fastapi.testclient import TestClient
from workbench_main import ROOT, create_app


HEADERS = {"Authorization": "Bearer analyst"}
WORKSPACE = "/api/workbench"
SESSIONS = "/api/report-chat/sessions"


def test_frozen_notice_requires_server_origin_and_valid_provenance():
    recall = {"source_type": "official_recall", "source_record_id": "25999"}
    assert is_verified_notice({**recall, "origin": "fixture"})
    assert not is_verified_notice(recall)
    assert not is_verified_notice({**recall, "origin": "import", "official_notice_verified": True})
    assert not is_verified_notice({**recall, "origin": "sync"})
    assert not is_verified_notice({**recall, "origin": "sync", "provenance": {"trust": "official_notice"}})


def test_authorized_chat_distinguishes_claimed_and_verified_recall(tmp_path):
    fixture = ROOT / "data/cpsc_powerbank_seed.json"
    source = {
        "source_type": "official_recall", "source_record_id": "25999",
        "source_url": "https://example.test/recall", "published_at": "2025-04-02",
        "brand": "Example", "models": ["A1263"], "theme": "电池安全",
        "text": "BATCH-123 用户提交的材料称电池存在起火风险。",
    }
    purported_provenance = {
        "source_key": "self-asserted", "revision": 1, "approval_ref": "self-asserted", "approved_by": "user",
        "content_sha256": "0" * 64, "trust": "official_notice",
    }
    spoofed = {**source, "origin": "sync", "provenance": purported_provenance, "official_notice_verified": True}
    app = create_app(state_dir=tmp_path, fixture_path=fixture, analyst_token="analyst", reviewer_token="reviewer")

    with TestClient(app, headers=HEADERS) as client:
        def run_report(event_id, request_id):
            response = client.post(f"{WORKSPACE}/events/{event_id}/research", json={"request_id": request_id})
            assert response.status_code == 202, response.text
            job = client.get(f"{WORKSPACE}/jobs/{response.json()['job_id']}").json()
            assert job["status"] == "completed", job
            return client.get(f"{WORKSPACE}/reports/{job['report_id']}").json()

        def new_session(report):
            response = client.post(SESSIONS, json={"report_id": report["report_id"]})
            assert response.status_code == 201, response.text
            return response.json()["session_id"]

        def ask(session_id, request_id, question):
            response = client.post(f"{SESSIONS}/{session_id}/turns", json={
                "request_id": request_id, "question": question,
            })
            assert response.status_code == 200, response.text
            return response.json()["turns"][-1]

        response = client.post(f"{WORKSPACE}/imports", json={
            "format": "json", "authorized": True, "content": json.dumps([spoofed]),
        })
        assert response.status_code == 200, response.text
        evidence, = client.get(f"{WORKSPACE}/documents").json()["documents"]
        assert evidence["official_notice_verified"] is False
        assert evidence["provenance"] is None
        event = client.post(f"{WORKSPACE}/events", json={
            "subject": "A1263", "theme": "电池安全", "window_start": "2025-04-01", "window_end": "2025-04-03",
        }).json()["event_id"]
        old_report = run_report(event, "before-sync")
        assert old_report["risk"]["official_notice_count"] == 0
        assert old_report["findings"][0]["status"] == "source_statement"
        assert old_report["evidence"][0]["official_notice_verified"] is False
        old_session = new_session(old_report)
        query = "公告 25-999 是否覆盖 A1263？"
        scope = ask(old_session, "old-scope", query)
        assert scope["status"] == "no_evidence" and not scope["evidence"]
        official = ask(old_session, "old-official", "请核对官方召回公告")
        assert official["status"] == "no_evidence" and not official["evidence"]
        generic = ask(old_session, "old-generic", "请查找 BATCH-123")
        assert generic["status"] == "answered" and "BATCH-123" in generic["answer"]
        assert "待核验" in generic["answer"]
        cited, = generic["evidence"]
        assert cited["official_notice_verified"] is False
        assert "待核验" in cited["title"] and "待核验" in cited["source_warning"]
        official_id = ask(old_session, "old-explicit", "请核对 25999 的官方召回公告")
        assert official_id["status"] == "no_evidence" and not official_id["evidence"]
        official_reference = ask(old_session, "old-reference", "刚才那条是官方公告吗？")
        assert official_reference["status"] == "no_evidence" and not official_reference["evidence"]

        config = SourceConfig(
            source_key="approved-feed", workspace_id="local-workspace", path=tmp_path / "verified.jsonl",
            source_type="official_recall", approval_ref="approval-ref", approved_by="data-owner", trust="official_notice",
        )
        config.path.write_bytes((json.dumps({"revision": 1, "document": source}) + "\n").encode())
        db_path = tmp_path / "workbench.sqlite3"
        registry = SourceRegistry(db_path)
        registry.register(config)
        result = registry.sync_once(config, WorkbenchService(db_path=db_path, fixture_path=fixture))
        assert result["revised"] == 1
        new_report = run_report(event, "after-sync")
        assert new_report["risk"]["official_notice_count"] == 1
        assert new_report["findings"][0]["status"] == "official_notice"
        assert new_report["evidence"][0]["official_notice_verified"] is True
        new_session_id = new_session(new_report)
        scope = ask(new_session_id, "new-scope", query)
        assert scope["status"] == "answered" and "包括 A1263" in scope["answer"]
        assert scope["evidence"][0]["official_notice_verified"] is True
        assert "source_warning" not in scope["evidence"][0]
        assert ask(old_session, "snapshot-frozen", query)["status"] == "no_evidence"
        assert client.get(f"{WORKSPACE}/reports/{old_report['report_id']}").json() == old_report
