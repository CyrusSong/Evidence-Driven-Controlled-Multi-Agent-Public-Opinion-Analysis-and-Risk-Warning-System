import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from app.report_chat.model_assist import ExcerptSelector
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from workbench_main import ROOT, create_app

ANALYST = {"Authorization": "Bearer test-analyst"}
REVIEWER = {"Authorization": "Bearer test-reviewer"}


def make_client(tmp_path: Path, **kwargs):
    return TestClient(create_app(
        state_dir=tmp_path, fixture_path=ROOT / "data/cpsc_powerbank_seed.json",
        analyst_token="test-analyst", reviewer_token="test-reviewer", **kwargs,
    ))


def run_report(client, *, import_fixture=True):
    if import_fixture:
        assert client.post("/api/workbench/imports/fixture", headers=ANALYST).status_code == 200
    created = client.post("/api/workbench/events", headers=ANALYST, json={
        "subject": "A1263", "theme": "电池安全",
        "window_start": "2019-01-01", "window_end": "2025-06-13",
    })
    assert created.status_code < 300, created.text
    event = created.json()["event_id"]
    job = client.post(f"/api/workbench/events/{event}/research", headers=ANALYST, json={"request_id": "test-run"})
    assert job.status_code == 202, job.text
    status = client.get(f"/api/workbench/jobs/{job.json()['job_id']}", headers=ANALYST).json()
    assert status["status"] == "completed", status
    return status["report_id"]


def test_report_chat_quotes_match_beyond_first_950_characters(tmp_path):
    anchor = "END-LOCATION-Q927"
    source_anchor = anchor.replace("-", "‐")
    text = "背景和记录。" * 275 + f"现场查验编号为 {source_anchor}，以此查询原始记录。"
    with make_client(tmp_path) as client:
        imported = client.post("/api/workbench/imports", headers=ANALYST, json={
            "format": "json", "authorized": True, "content": json.dumps([{
                "source_type": "authorized_document", "source_record_id": "authorized-qa-1",
                "source_url": "https://example.com/authorized-qa-1", "published_at": "2025-06-12",
                "brand": "QA", "models": ["A1263"], "theme": "电池安全", "text": text,
            }]),
        })
        assert imported.status_code == 200 and imported.json()["inserted"] == 1, imported.text
        report_id = run_report(client, import_fixture=False)
        sessions = "/api/report-chat/sessions"
        session = client.post(sessions, headers=ANALYST, json={"report_id": report_id})
        assert session.status_code == 201, session.text
        result = client.post(f"{sessions}/{session.json()['session_id']}/turns", headers=ANALYST, json={
            "request_id": "late-match", "question": f"请查找 {anchor}",
        })
        assert result.status_code == 200, result.text
        turn = result.json()["turns"][-1]
        assert turn["status"] == "answered"
        assert source_anchor in turn["answer"]
        assert len(turn["evidence"]) == 1
        assert source_anchor in turn["evidence"][0]["excerpt"]


def test_full_report_chat_roles_preferences_and_skill(tmp_path):
    with make_client(tmp_path) as client:
        report_id = run_report(client)
        url = "/api/report-chat/sessions"
        created = client.post(url, headers=ANALYST, json={"report_id": report_id})
        assert created.status_code == 201, created.text
        session = f"{url}/{created.json()['session_id']}"
        assert client.get(session, headers=REVIEWER).status_code == 404
        assert client.get(session).status_code == 401
        answer = client.post(f"{session}/turns", headers=ANALYST, json={
            "request_id": "turn", "question": "对比 2024-08-01 和 2025-06-13 的变化",
        }).json()
        assert answer["state"]["skill"]["name"] == "compare-time-windows"
        assert [item["source_record_id"] for item in answer["turns"][-1]["evidence"]] == ["25338"]
        assert client.put("/api/report-chat/preferences", headers=ANALYST, json={
            "detail_level": "brief", "expires_in_days": 30,
        }).status_code == 200
        assert client.get("/api/report-chat/preferences", headers=REVIEWER).json() == {"detail_level": None}
        assert client.delete(session, headers=ANALYST).status_code == 204
        assert client.get(session, headers=ANALYST).status_code == 404
        download = client.get(f"/api/workbench/reports/{report_id}/download", headers=ANALYST)
        assert download.status_code == 200 and "25338" in download.text


def test_report_chat_explains_risk_and_follows_classified_sources(tmp_path):
    model_questions = []

    def respond(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        model_questions.append(context["question"])
        return httpx.Response(503)

    selector = ExcerptSelector("http://model.test/chat", "test", "", httpx.MockTransport(respond))
    with make_client(tmp_path, selector=selector) as client:
        report_id = run_report(client)
        created = client.post("/api/report-chat/sessions", headers=ANALYST, json={"report_id": report_id})
        assert created.status_code == 201, created.text
        session = f"/api/report-chat/sessions/{created.json()['session_id']}"

        def ask(request_id, question):
            response = client.post(f"{session}/turns", headers=ANALYST, json={
                "request_id": request_id, "question": question,
            })
            assert response.status_code == 200, response.text
            return response.json()["turns"][-1]

        recorded = client.get(f"/api/workbench/reports/{report_id}", headers=ANALYST).json()
        explanation = ask("explain", "为什么评成高风险？哪些是官方核验材料，哪些是消费者陈述？")
        assert explanation["status"] == "answered"
        assert "本版规则评分为高风险" in explanation["answer"]
        assert recorded["risk"]["rule_version"] in explanation["answer"]
        assert all(reason in explanation["answer"] for reason in recorded["risk"]["reasons"])
        assert "高风险规则所用的已核验召回公告" in explanation["answer"]
        assert "提交者陈述" in explanation["answer"]
        assert [item["official_notice_verified"] for item in explanation["evidence"]] == [True, False, False]
        assert not model_questions

        selected = ask("followup", "展开第二条")
        assert [item["evidence_id"] for item in selected["evidence"]] == [explanation["evidence"][1]["evidence_id"]]

        incidents = ask("incident-overview", "有哪些公开事故报告？")
        assert incidents["status"] == "answered"
        assert "2 条公开事故报告" in incidents["answer"]
        assert [item["source_type"] for item in incidents["evidence"]] == ["public_incident_report"] * 2
        assert model_questions == ["展开第二条"]


def test_model_only_accepts_exact_excerpts(tmp_path):
    def respond(request):
        assert "Authorization" not in request.headers
        sent = json.loads(request.content)
        context = json.loads(sent["messages"][1]["content"])
        first_id = next(iter(context["passages"]))
        selection = first_id if context["question"].startswith("请核对") else "其余内容由我编造"
        message = json.dumps({"passage_ids": [selection]})
        return httpx.Response(200, json={"choices": [{"message": {"content": message}}]})

    selector = ExcerptSelector("http://model.test/chat", "test", "", httpx.MockTransport(respond))
    with make_client(tmp_path, selector=selector) as client:
        report = run_report(client)
        session = client.post("/api/report-chat/sessions", headers=ANALYST, json={"report_id": report})
        endpoint = f"/api/report-chat/sessions/{session.json()['session_id']}/turns"
        accepted = client.post(endpoint, headers=ANALYST, json={
            "request_id": "first", "question": "请核对官方召回公告",
        }).json()
        quote = accepted["turns"][-1]
        original_excerpt = quote["evidence"][0]["excerpt"].splitlines()[0]
        assert "与追问相关的证据片段" in quote["answer"]
        assert original_excerpt in quote["answer"].partition("与追问相关的证据片段")[2]
        fallback = client.post(endpoint, headers=ANALYST, json={
            "request_id": "second", "question": "显示官方召回公告",
        }).json()
        assert "其余内容由我编造" not in fallback["turns"][-1]["answer"]
        assert fallback["turns"][-1]["evidence"]
        request_for_original = client.post(endpoint, headers=ANALYST, json={
            "request_id": "third", "question": "逐字引用官方公告中关于火灾风险的原文",
        }).json()["turns"][-1]
        assert request_for_original["status"] == "no_evidence"
        assert "请通过下方来源链接核对原文" in request_for_original["answer"]
        assert all(doc["source_type"] == "official_recall" for doc in request_for_original["evidence"])
        rating = client.post(endpoint, headers=ANALYST, json={
            "request_id": "fourth", "question": "请引用本版风险分数的依据",
        }).json()["turns"][-1]
        assert rating["status"] == "answered"
        assert "本版规则评分为" in rating["answer"]


def test_ocr_recognizes_real_image_and_ignores_invalid_bytes(tmp_path):
    pytest.importorskip("rapidocr_onnxruntime")
    img = Image.new("RGB", (490, 170), "white")
    ImageDraw.Draw(img).text((28, 35), "MODEL A1263", font=ImageFont.load_default(size=55), fill="black")
    data = BytesIO()
    img.save(data, format="PNG")
    with make_client(tmp_path) as client:
        url = "/api/workbench/ocr"
        assert client.post(url, headers=ANALYST, files={"file": ("bad.png", b"bad")}).status_code == 422
        result = client.post(url, headers=ANALYST, files={"file": ("label.png", data.getvalue(), "image/png")})
        assert result.status_code == 200, result.text
        assert any("A1263" in item["text"] and len(item["polygon"]) == 4 for item in result.json()["regions"])

def test_read_only_mcp_uses_same_frozen_report(tmp_path):
    import asyncio

    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    app = create_app(
        state_dir=tmp_path, fixture_path=ROOT / "data/cpsc_powerbank_seed.json",
        analyst_token="test-analyst", reviewer_token="test-reviewer",
    )

    async def verify():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            base_url = "http://127.0.0.1"
            async with httpx2.AsyncClient(transport=transport, base_url=base_url) as anonymous:
                assert (await anonymous.post("/mcp/", json={})).status_code == 401
            async with httpx2.AsyncClient(transport=transport, base_url=base_url, headers=ANALYST) as http:
                assert (await http.post("/api/workbench/imports/fixture")).status_code == 200
                event = (await http.post("/api/workbench/events", json={
                    "subject": "A1263", "theme": "电池安全",
                    "window_start": "2019-01-01", "window_end": "2025-06-13",
                })).json()
                job = (await http.post(
                    f"/api/workbench/events/{event['event_id']}/research", json={"request_id": "mcp-run"},
                )).json()
                report_id = (await http.get(f"/api/workbench/jobs/{job['job_id']}")).json()["report_id"]
                rest_report = (await http.get(f"/api/workbench/reports/{report_id}")).json()
                async with (
                    streamable_http_client(base_url + "/mcp/", http_client=http) as (reader, writer),
                    ClientSession(reader, writer) as session,
                ):
                    await session.initialize()
                    listed = await session.list_tools()
                    assert {item.name for item in listed.tools} == {"get_evidence", "get_report", "search_evidence"}
                    result = await session.call_tool("get_report", {"report_id": report_id})
                    assert not result.is_error, result
                    assert result.structured_content["snapshot_id"] == rest_report["snapshot_id"]
                    citation = rest_report["evidence"][0]["evidence_id"]
                    fetched = await session.call_tool("get_evidence", {"report_id": report_id, "evidence_id": citation})
                    assert fetched.structured_content["evidence_id"] == citation

    asyncio.run(verify())
