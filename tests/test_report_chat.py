"""Regression checks for the local multi-turn evidence replay."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient
from report_chat_demo import DEFAULT_FIXTURE, create_app

API = "/api/report-chat"


def open_session(client: TestClient, model: str = "A1263", as_of: str = "2024-08-01") -> str:
    response = client.post(f"{API}/sessions", json={"model": model, "as_of": as_of})
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def turn(client: TestClient, session_id: str, request_id: str, question: str) -> dict:
    response = client.post(
        f"{API}/sessions/{session_id}/turns",
        json={"request_id": request_id, "question": question},
    )
    assert response.status_code == 200, response.text
    return response.json()


def ids(session: dict) -> list[str]:
    return [evidence["source_record_id"] for evidence in session["turns"][-1]["evidence"]]


def test_historical_replay_and_followup(tmp_path: Path):
    database = tmp_path / "chat.sqlite3"
    with TestClient(create_app(db_path=database)) as client:
        session_id = open_session(client)
        first = turn(client, session_id, "1", "有哪些公开事故报告？")
        assert ids(first) == ["20190604-FDEFD-1878450", "20240617-4480B-2147338557"]
        second = turn(client, session_id, "2", "那第二条呢？")
        assert ids(second) == [ids(first)[1]]
        old_recall = turn(client, session_id, "3", "有官方召回公告吗？")
        assert ids(old_recall) == []

    with TestClient(create_app(db_path=database)) as client:
        reloaded = client.get(f"{API}/sessions/{session_id}").json()
        assert reloaded == old_recall
        newer = turn(client, session_id, "4", "截至 2025-06-13 和之前相比有什么变化？")
        notices = [item for item in newer["turns"][-1]["evidence"] if item["source_type"] == "official_recall"]
        assert [item["source_record_id"] for item in notices] == ["25338"]
        assert newer["state"]["as_of"] == "2025-06-13"
        assert newer["as_of"] == "2025-06-13"
        assert newer["turns"][:3] == old_recall["turns"]


def test_different_model_is_marked_and_approval_remains_read_only(tmp_path: Path):
    with TestClient(create_app(db_path=tmp_path / "chat.sqlite3")) as client:
        session_id = open_session(client, as_of="2024-10-18")
        result = turn(client, session_id, "1", "同品牌公告 25011 是否覆盖这个型号？")
        assert ids(result) == ["25011"]
        assert result["turns"][-1]["evidence"][0]["applicability"] == "different_model"
        rejected = turn(client, session_id, "2", "请你批准并发布预警")
        assert rejected["turns"][-1]["status"] == "out_of_scope"
        assert ids(rejected) == []


def test_session_snapshot_survives_new_fixture_version(tmp_path: Path):
    database = tmp_path / "chat.sqlite3"
    fixture = tmp_path / "fixture.json"
    initial = json.loads(DEFAULT_FIXTURE.read_text(encoding="utf-8"))
    fixture.write_text(json.dumps(initial), encoding="utf-8")
    with TestClient(create_app(db_path=database, fixture_path=fixture)) as client:
        original = open_session(client, as_of="2025-06-13")
        initial["documents"] = []
        fixture.write_text(json.dumps(initial), encoding="utf-8")
        assert ids(turn(client, original, "1", "有召回吗？")) == ["25338"]
        newer = open_session(client, as_of="2025-06-13")
        assert ids(turn(client, newer, "1", "有召回吗？")) == []


def test_preferences_can_be_saved_revised_restarted_and_deleted(tmp_path: Path):
    database = tmp_path / "chat.sqlite3"
    with TestClient(create_app(db_path=database)) as client:
        assert client.get(f"{API}/preferences").json() == {"detail_level": None}
        assert client.put(f"{API}/preferences", json={"detail_level": "brief"}).status_code == 200
        session_id = open_session(client)
        concise = turn(client, session_id, "1", "有哪些公开事故报告？")

    with TestClient(create_app(db_path=database)) as client:
        assert client.get(f"{API}/preferences").json() == {"detail_level": "brief"}
        assert client.put(f"{API}/preferences", json={"detail_level": "detailed"}).status_code == 200
        detailed = turn(client, session_id, "2", "有哪些公开事故报告？")
        assert len(detailed["turns"][-1]["answer"]) > len(concise["turns"][-1]["answer"])
        assert detailed["turns"][0] == concise["turns"][0]
        assert client.delete(f"{API}/preferences").json() == {"detail_level": None}


def test_duplicate_concurrent_request_is_idempotent(tmp_path: Path):
    with TestClient(create_app(db_path=tmp_path / "chat.sqlite3")) as client:
        session_id = open_session(client)
        other_session = open_session(client, model="A1647")
        payload = {"request_id": "same", "question": "有哪些公开事故报告？"}
        path = f"{API}/sessions/{session_id}/turns"

        def send(_):
            return client.post(path, json=payload)

        with ThreadPoolExecutor(max_workers=4) as executor:
            replies = list(executor.map(send, range(4)))

        assert all(reply.status_code == 200 for reply in replies)
        assert all(reply.json() == replies[0].json() for reply in replies)
        assert len(replies[0].json()["turns"]) == 1
        assert client.get(f"{API}/sessions/{other_session}").json()["turns"] == []
        conflict = client.post(path, json={**payload, "question": "有召回吗？"})
        assert conflict.status_code == 409


def test_bad_scope_and_unknown_session(tmp_path: Path):
    with TestClient(create_app(db_path=tmp_path / "chat.sqlite3")) as client:
        assert client.post(f"{API}/sessions", json={"as_of": "2024-02-30"}).status_code == 422
        assert client.get(f"{API}/sessions/00000000-0000-0000-0000-000000000000").status_code == 404

def test_long_context_stays_bounded_and_old_evidence_can_be_retrieved(tmp_path: Path):
    with TestClient(create_app(db_path=tmp_path / "chat.sqlite3")) as client:
        session_id = open_session(client)
        first = turn(client, session_id, "first", "有哪些公开事故报告？")
        original = ids(first)[0]
        for number in range(30):
            history = turn(client, session_id, f"turn-{number}", "有官方召回公告吗？")
        assert len(history["turns"]) == 31
        assert len(json.dumps(history["state"])) < 350
        result = turn(client, session_id, "original", f"查找报告 {original}")
        assert ids(result) == [original]
