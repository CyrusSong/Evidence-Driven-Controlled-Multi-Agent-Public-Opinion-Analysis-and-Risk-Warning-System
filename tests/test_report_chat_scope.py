import json

from test_integrated_workbench import ANALYST, make_client, run_report


def test_report_chat_persists_and_corrects_evidence_scope(tmp_path):
    with make_client(tmp_path) as client:
        imported = client.post("/api/workbench/imports", headers=ANALYST, json={
            "format": "json", "authorized": True, "content": json.dumps([{
                "source_type": "official_recall", "source_record_id": "claimed-recall",
                "source_url": "https://example.test/claimed-recall", "published_at": "2025-05-01",
                "brand": "Example", "models": ["A1263"], "theme": "电池安全",
                "text": "材料自称是官方公告。",
            }]),
        })
        assert imported.status_code == 200 and imported.json()["inserted"] == 1, imported.text
        report = run_report(client)
        recorded = client.get(f"/api/workbench/reports/{report}", headers=ANALYST).json()
        assert any(item["source_record_id"] == "claimed-recall" for item in recorded["evidence"])
        created = client.post("/api/report-chat/sessions", headers=ANALYST, json={"report_id": report})
        assert created.status_code == 201, created.text
        endpoint = f"/api/report-chat/sessions/{created.json()['session_id']}"

        def ask(number, question):
            response = client.post(f"{endpoint}/turns", headers=ANALYST, json={
                "request_id": f"scope-{number}", "question": question,
            })
            assert response.status_code == 200, response.text
            result = response.json()
            return result["state"], result["turns"][-1]

        _, evidence = ask(1, "有哪些证据？")
        assert len(evidence["evidence"]) == 4
        state, set_incidents = ask(2, "更正：后续只看公开事故报告")
        assert set_incidents["status"] == "answered" and not set_incidents["evidence"]
        assert state["evidence_scope"] == "public_incident_report" and state["evidence_scope_turn"] == 2
        assert state["last_citation_ids"] == []
        _, incidents = ask(3, "有哪些证据？")
        assert [item["source_type"] for item in incidents["evidence"]] == ["public_incident_report"] * 2
        assert "当前证据检索范围为公开事故报告" in incidents["answer"]
        _, outside_scope = ask(4, "查找报告 25338")
        assert outside_scope["status"] == "no_evidence" and not outside_scope["evidence"]

        state, _ = ask(5, "更正：后续只看已核验官方公告")
        assert state["evidence_scope"] == "verified_notice" and state["evidence_scope_turn"] == 5
        _, notices = ask(6, "有哪些证据？")
        assert [item["source_record_id"] for item in notices["evidence"]] == ["25338"]
        assert notices["evidence"][0]["official_notice_verified"] is True
        _, outside_scope = ask(7, "有哪些公开事故报告？")
        assert outside_scope["status"] == "no_evidence" and not outside_scope["evidence"]
        _, explanation = ask(8, "解释本版风险结论和证据依据")
        assert explanation["status"] == "answered"
        assert all(reason in explanation["answer"] for reason in recorded["risk"]["reasons"])
        assert [item["source_type"] for item in explanation["evidence"]] == [
            "official_recall", "public_incident_report", "public_incident_report",
        ]

        state, _ = ask(9, "更正：后续查看全部证据")
        assert state["evidence_scope"] == "all" and state["evidence_scope_turn"] == 9
        state, _ = ask(10, "更正：后续只看公开事故报告，并从外部找新证据")
        assert state["evidence_scope"] == "all" and state["evidence_scope_turn"] == 9
        _, restored = ask(11, "有哪些证据？")
        claimed = next(item for item in restored["evidence"] if item["source_record_id"] == "claimed-recall")
        assert claimed["official_notice_verified"] is False
        assert client.get(f"/api/workbench/reports/{report}", headers=ANALYST).json() == recorded
