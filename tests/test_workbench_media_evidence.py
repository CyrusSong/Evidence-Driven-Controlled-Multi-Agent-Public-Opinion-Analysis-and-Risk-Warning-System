import json

from test_integrated_workbench import ANALYST, make_client


def test_media_evidence_keeps_video_timestamps_and_cards_in_the_frozen_report(tmp_path):
    common = {
        "source_type": "media_report", "source_url": "https://example.test/authorized-source",
        "brand": "示例品牌", "models": ["EX42"], "theme": "电池安全",
    }
    video = {
        **common, "source_record_id": "local-example-video", "published_at": "2025-06-11",
        "text_kind": "video_extract", "text": "电池外盒。后盖编码 BATTERY-77。",
        "video_sha256": "f" * 64, "video_duration_ms": 10_000,
        "video_segments": [
            {"kind": "asr", "text": "电池外盒", "start_ms": 0, "end_ms": 2000},
            {"kind": "ocr", "text": "后盖编码 BATTERY-77", "start_ms": 7000, "end_ms": 7500},
        ],
    }
    card = {
        **common, "source_record_id": "weather-card", "published_at": "2025-06-12",
        "text_kind": "search_card", "text": "天气观测｜地点 SampleCity｜状态 多云",
        "search_card": {"card_type": "weather", "provider": "test", "observed_at": "2025-06-12T12:00:00Z",
                        "fields": {"地点": "SampleCity", "状态": "多云"}},
    }
    with make_client(tmp_path) as client:
        def upload(docs):
            return client.post("/api/workbench/imports", headers=ANALYST, json={
                "format": "json", "authorized": True, "content": json.dumps(docs),
            })

        assert upload([{**video, "source_type": "public_incident_report"}]).status_code == 422
        assert upload([{**card, "published_at": "2025-06-11"}]).status_code == 422
        assert upload([video, card]).json()["inserted"] == 2
        assert upload([{**video, "source_record_id": "repost-of-video", "text": "重新生成的转写"}]).json()["duplicates"] == 1
        event = client.post("/api/workbench/events", headers=ANALYST, json={
            "subject": "EX42", "theme": "电池安全", "window_start": "2025-06-01", "window_end": "2025-06-13",
        }).json()
        job = client.post(f"/api/workbench/events/{event['event_id']}/research", headers=ANALYST,
                          json={"request_id": "media"}).json()
        report_id = client.get(f"/api/workbench/jobs/{job['job_id']}", headers=ANALYST).json()["report_id"]
        report = client.get(f"/api/workbench/reports/{report_id}", headers=ANALYST).json()
        assert report["risk"]["public_incident_count"] == report["risk"]["official_notice_count"] == 0
        assert report["risk"]["level"] == "low"

        session = client.post("/api/report-chat/sessions", headers=ANALYST, json={"report_id": report_id}).json()

        def ask(key, question):
            response = client.post(f"/api/report-chat/sessions/{session['session_id']}/turns", headers=ANALYST,
                                   json={"request_id": key, "question": question})
            assert response.status_code == 200, response.text
            return response.json()["turns"][-1]

        found = ask("video", "BATTERY-77")
        assert found["status"] == "answered"
        cited = found["evidence"][0]
        assert cited["video_locator"] == {"segment_id": "video:1", "video_sha256": "f" * 64,
                                          "kind": "ocr", "start_ms": 7000, "end_ms": 7500}
        assert ask("continue", "展开第一条")["evidence"][0]["video_locator"] == cited["video_locator"]
        assert ask("card", "SampleCity")["evidence"][0]["search_card"]["fields"]["状态"] == "多云"
        assert ask("recall", "查看第 1 轮的第 1 条证据")["evidence"][0]["video_locator"] == cited["video_locator"]
