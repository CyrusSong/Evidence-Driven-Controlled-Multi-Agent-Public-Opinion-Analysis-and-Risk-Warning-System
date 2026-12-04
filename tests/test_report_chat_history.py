import json
import sqlite3

from test_integrated_workbench import ANALYST, REVIEWER, make_client, run_report


def test_report_chat_pages_history_and_recalls_a_citation_outside_the_page(tmp_path):
    with make_client(tmp_path) as client:
        report_id = run_report(client)
        opened = client.post("/api/report-chat/sessions?limit=2", headers=ANALYST, json={"report_id": report_id})
        assert opened.status_code == 201
        assert opened.json()["history"] == {"has_more": False, "next_before": None}
        url = f"/api/report-chat/sessions/{opened.json()['session_id']}"

        def ask(request_id, question):
            response = client.post(f"{url}/turns?limit=2", headers=ANALYST, json={
                "request_id": request_id, "question": question,
            })
            assert response.status_code == 200, response.text
            return response.json()

        first = ask("first", "有哪些公开事故报告？")["turns"][0]["evidence"][1]
        for turn_number in range(2, 6):
            ask(f"turn-{turn_number}", "解释本版风险结论和证据依据")
        latest = ask("recall", "回到第 1 轮的第 2 条证据")
        assert latest["state"]["turn_count"] == 6
        assert [turn["ordinal"] for turn in latest["turns"]] == [5, 6]
        recalled = latest["turns"][-1]["evidence"][0]
        assert recalled["evidence_id"] == first["evidence_id"]
        assert recalled["report_id"] == report_id and recalled["excerpt"] == first["excerpt"]
        assert latest["history"] == {"has_more": True, "next_before": 5}

        for cursor, expected, next_cursor in ((5, [3, 4], 3), (3, [1, 2], None), (1, [], None)):
            page = client.get(f"{url}?limit=2&before={cursor}", headers=ANALYST).json()
            assert [turn["ordinal"] for turn in page["turns"]] == expected
            assert page["history"] == {"has_more": next_cursor is not None, "next_before": next_cursor}
        assert client.get(url, headers=ANALYST).json()["turns"][-1]["ordinal"] == 6
        assert client.get(f"{url}?limit=0", headers=ANALYST).status_code == 422
        assert client.get(f"{url}?limit=2&before=0", headers=ANALYST).status_code == 422
        assert client.get(f"{url}?limit=2&before=5", headers=REVIEWER).status_code == 404
        assert ask("recall", "回到第 1 轮的第 2 条证据") == latest
        missing = ask("missing", "回到第 99 轮的第 2 条证据")["turns"][-1]
        assert missing["status"] == "no_evidence" and not missing["evidence"]


def test_report_chat_rebuilds_citation_history_when_restoring_an_existing_session(tmp_path):
    with make_client(tmp_path) as client:
        report_id = run_report(client)
        opened = client.post("/api/report-chat/sessions?limit=2", headers=ANALYST, json={"report_id": report_id})
        session_id = opened.json()["session_id"]
        url = f"/api/report-chat/sessions/{session_id}/turns?limit=2"

        def ask(key, question):
            response = client.post(url, headers=ANALYST, json={"request_id": key, "question": question})
            assert response.status_code == 200, response.text
            return response.json()

        missing = ask("missing", "最早提到的那份公告")
        assert missing["turns"][-1]["status"] == "no_evidence"
        first = ask("notice", "有官方召回公告吗？")["turns"][-1]["evidence"][0]
        ask("incident", "有哪些公开事故报告？")
        ask("correction", "更正：后续只看公开事故报告")
        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            saved = connection.execute("SELECT state_json FROM report_chat_session WHERE session_id=?", (session_id,)).fetchone()
            state = json.loads(saved[0])
            del state["citation_history"]
            connection.execute("UPDATE report_chat_session SET state_json=? WHERE session_id=?", (json.dumps(state), session_id))

        recalled = ask("earliest", "最早提到的那份公告")
        turn = recalled["turns"][-1]
        assert turn["status"] == "answered"
        assert "第 2 轮的第 1 条证据" in turn["answer"]
        assert turn["evidence"][0]["evidence_id"] == first["evidence_id"]
        assert recalled["state"]["evidence_scope"] == "public_incident_report"

        latest = ask("latest", "最近提到的公告")
        assert "第 2 轮的第 1 条证据" in latest["turns"][-1]["answer"]
        assert latest["state"]["citation_history"]["verified_notice"] == {"first": 2, "last": 2}
        ambiguous = ask("ambiguous", "最早提到的事故报告")
        assert ambiguous["turns"][-1]["status"] == "clarification_required"
        assert ambiguous["turns"][-1]["evidence"] == []
