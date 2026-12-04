import sqlite3

from test_integrated_workbench import ANALYST, REVIEWER, make_client, run_report


SESSIONS = "/api/report-chat/sessions"


def _start(client, report_id, headers=ANALYST):
    response = client.post(SESSIONS, headers=headers, json={"report_id": report_id})
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def test_report_chat_catalog_pages_private_sessions_for_each_report_version(tmp_path):
    with make_client(tmp_path) as client:
        report_id = run_report(client)
        first = _start(client, report_id)
        empty = _start(client, report_id)
        reviewer = _start(client, report_id, headers=REVIEWER)
        hint = "请核对事故证据。" * 20
        response = client.post(f"{SESSIONS}/{first}/turns", headers=ANALYST, json={"question": hint, "request_id": "first"})
        assert response.status_code == 200, response.text
        report = client.get(f"/api/workbench/reports/{report_id}", headers=ANALYST).json()
        second_run = client.post(f"/api/workbench/events/{report['event_id']}/research", headers=ANALYST, json={"request_id": "second"})
        assert second_run.status_code == 202, second_run.text
        job = client.get(f"/api/workbench/jobs/{second_run.json()['job_id']}", headers=ANALYST).json()
        newer_session = _start(client, job["report_id"])

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
        connection.execute("DROP INDEX report_chat_session_catalog")

    with make_client(tmp_path) as client:
        criteria = {"report_id": report_id, "limit": 1}
        page = client.get(SESSIONS, headers=ANALYST, params=criteria).json()
        entry = page["sessions"][0]
        assert entry == {"session_id": first, "turn_count": 1, "updated_at": entry["updated_at"], "first_question": hint[:120]}
        following = client.get(SESSIONS, headers=ANALYST, params={**criteria, "before": page["next_before"]}).json()
        assert following["next_before"] is None
        assert following["sessions"][0]["session_id"] == empty
        assert following["sessions"][0]["first_question"] is None
        reviewer_page = client.get(SESSIONS, headers=REVIEWER, params=criteria).json()
        assert [match["session_id"] for match in reviewer_page["sessions"]] == [reviewer]
        newer_page = client.get(SESSIONS, headers=ANALYST, params={**criteria, "report_id": job["report_id"]}).json()
        assert [match["session_id"] for match in newer_page["sessions"]] == [newer_session]
        assert client.get(SESSIONS, headers=ANALYST, params={**criteria, "before": "bad"}).status_code == 422


def test_report_chat_rechecks_report_access_for_saved_and_replayed_turns(tmp_path):
    with make_client(tmp_path) as client:
        report_id = run_report(client)
        session = f"{SESSIONS}/{_start(client, report_id)}"
        payload = {"question": "有哪些官方召回公告？", "request_id": "cached"}
        answered = client.post(f"{session}/turns", headers=ANALYST, json=payload)
        assert answered.status_code == 200 and answered.json()["turns"]

        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            connection.execute(
                "UPDATE wb_events SET workspace_id=? WHERE event_id=(SELECT event_id FROM wb_reports WHERE report_id=?)",
                ("unavailable-workspace", report_id),
            )
        assert client.get(f"/api/workbench/reports/{report_id}", headers=ANALYST).status_code == 404
        assert client.get(SESSIONS, headers=ANALYST, params={"report_id": report_id}).status_code == 404
        assert client.get(session, headers=ANALYST).status_code == 404
        assert client.post(f"{session}/turns", headers=ANALYST, json=payload).status_code == 404
        assert client.post(f"{session}/turns", headers=ANALYST, json={**payload, "request_id": "new"}).status_code == 404
        assert client.delete(session, headers=REVIEWER).status_code == 404
        assert client.delete(session, headers=ANALYST).status_code == 204
