from test_integrated_workbench import ANALYST, REVIEWER, make_client, run_report


def _rerun(client, event_id, request_id):
    response = client.post(f"/api/workbench/events/{event_id}/research", headers=ANALYST, json={"request_id": request_id})
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    job = client.get(f"/api/workbench/jobs/{job_id}", headers=ANALYST).json()
    assert job["status"] == "completed", job
    return job["report_id"]


def _turn_url(client, report_id):
    sessions = "/api/report-chat/sessions"
    created = client.post(sessions, headers=ANALYST, json={"report_id": report_id})
    assert created.status_code == 201, created.text
    return f"{sessions}/{created.json()['session_id']}/turns"


def test_compare_previous_in_same_chat_and_follow_the_numbered_versioned_evidence(tmp_path):
    with make_client(tmp_path) as client:
        older_id = run_report(client, import_fixture=False)
        first_url = _turn_url(client, older_id)
        first = client.post(first_url, headers=ANALYST, json={"request_id": "first", "question": "和上一版相比有什么变化？"})
        assert first.status_code == 200, first.text
        assert first.json()["turns"][-1]["status"] == "no_evidence"

        older = client.get(f"/api/workbench/reports/{older_id}", headers=ANALYST).json()
        assert client.post("/api/workbench/imports/fixture", headers=ANALYST).status_code == 200
        newer_id = _rerun(client, older["event_id"], "v2")
        url = _turn_url(client, newer_id)
        previous = client.post(url, headers=ANALYST, json={"request_id": "natural", "question": "和上一版相比有什么变化？"})
        assert previous.status_code == 200, previous.text
        turn = previous.json()["turns"][-1]
        assert turn["status"] == "answered" and turn["evidence"]
        assert {item["report_id"] for item in turn["evidence"]} == {newer_id}
        assert {item["report_version"] for item in turn["evidence"]} == {2}
        assert previous.json()["state"]["report_id"] == newer_id

        continued = client.post(url, headers=ANALYST, json={"request_id": "follow", "question": "展开第一条"})
        assert continued.status_code == 200, continued.text
        assert continued.json()["turns"][-1]["evidence"] == turn["evidence"][:1]
        second = client.post(url, headers=ANALYST, json={"request_id": "second", "question": "那第二条呢？"})
        assert second.status_code == 200, second.text
        assert second.json()["turns"][-1]["evidence"] == turn["evidence"][1:2]

        other = client.post("/api/workbench/events", headers=ANALYST, json={
            "subject": "A1257", "theme": "电池安全", "window_start": "2019-01-01", "window_end": "2025-06-13",
        }).json()
        unrelated = _rerun(client, other["event_id"], "other")
        payload = {"request_id": "compare", "question": "比较报告版本", "compare_report_id": unrelated}
        assert client.post(url, headers=ANALYST, json=payload).status_code == 404
        assert client.post(url, headers=REVIEWER, json={**payload, "compare_report_id": older_id}).status_code == 404
        assert client.post(url, headers=ANALYST, json={**payload, "compare_report_id": newer_id}).status_code == 404

        payload["compare_report_id"] = older_id
        explicit = client.post(url, headers=ANALYST, json=payload)
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["turns"][-1]["answer"] == turn["answer"]
        assert client.post(url, headers=ANALYST, json=payload).json() == explicit.json()
        assert client.post(url, headers=ANALYST, json={**payload, "compare_report_id": unrelated}).status_code == 409
