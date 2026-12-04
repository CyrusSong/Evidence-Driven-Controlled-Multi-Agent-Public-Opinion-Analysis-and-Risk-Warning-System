import json

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.workbench.lead_search import create_lead_search_router
from app.workbench_identity import make_identity_dependency


PATH = "/api/workbench/lead-search"
ANALYST = {"Authorization": "Bearer test-analyst"}


def _client(key, handler):
    app = FastAPI()
    app.include_router(create_lead_search_router(
        make_identity_dependency("test-analyst", "test-reviewer"), key,
        transport=httpx.MockTransport(handler),
    ))
    return TestClient(app)


def test_public_topic_search_uses_workbench_identity_and_returns_source_links():
    def search(request):
        assert request.url == httpx.URL("https://api.tavily.com/search")
        assert request.headers["Authorization"] == "Bearer provider-key"
        assert json.loads(request.content)["query"] == "产品维修服务政策"
        return httpx.Response(200, json={"results": [
            {"title": "来源一", "url": "https://example.com/article", "content": "来源摘录"},
            {"title": "重复来源", "url": "https://example.com/article"},
            {"title": "无效链接", "url": "javascript:alert(1)"},
        ]})

    with _client("provider-key", search) as client:
        assert client.get(f"{PATH}/status").json() == {"available": True, "provider": "Tavily"}
        body = {"query": "  产品维修服务政策  "}
        assert client.post(PATH, json=body).status_code == 401
        response = client.post(PATH, headers=ANALYST, json=body)
        assert response.status_code == 200
        assert response.json()["results"] == [
            {"title": "来源一", "url": "https://example.com/article", "snippet": "来源摘录"},
        ]


def test_unavailable_search_returns_actionable_error_without_provider_details():
    for key in ("", "provider-key"):
        with _client(key, lambda request: httpx.Response(429, text="internal-key-details")) as client:
            assert client.get(f"{PATH}/status").json()["available"] is bool(key)
            assert client.post(PATH, headers=ANALYST, json={"query": " "}).status_code == 422
            response = client.post(PATH, headers=ANALYST, json={"query": "维修服务政策"})
            assert response.status_code == 503
            assert "internal-key-details" not in response.text
