"""Public web searches initiated by authenticated workbench users."""

from collections.abc import Callable
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints

_PROVIDER = "Tavily"
_ENDPOINT = "https://api.tavily.com/search"
_MAX_RESULTS = 6


class LeadSearchRequest(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]


def _parse_results(payload: object) -> list[dict[str, str]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise HTTPException(status_code=502, detail="搜索服务返回了无法识别的数据")
    results = []
    seen = set()
    for item in payload["results"][:_MAX_RESULTS]:
        if not isinstance(item, dict):
            continue
        title, url = item.get("title"), item.get("url")
        if not isinstance(title, str) or not title.strip() or not isinstance(url, str) or url in seen:
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
            continue
        snippet = item.get("content")
        results.append({
            "title": title.strip()[:300], "url": url,
            "snippet": snippet.strip()[:1200] if isinstance(snippet, str) else "",
        })
        seen.add(url)
    return results


def create_lead_search_router(
    resolve_identity: Callable, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/workbench/lead-search", tags=["public lead search"])
    api_key = api_key.strip()

    @router.get("/status")
    def status() -> dict:
        return {"available": bool(api_key), "provider": _PROVIDER}

    @router.post("")
    async def search(payload: LeadSearchRequest, _actor=Depends(resolve_identity)) -> dict:
        if not api_key:
            raise HTTPException(status_code=503, detail="本机尚未配置公开搜索服务")
        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as client:
                response = await client.post(
                    _ENDPOINT, headers={"Authorization": f"Bearer {api_key}"},
                    json={"query": payload.query, "max_results": _MAX_RESULTS, "search_depth": "basic"},
                )
        except httpx.TimeoutException as error:
            raise HTTPException(status_code=504, detail="公开搜索超时，请稍后重试") from error
        except httpx.RequestError as error:
            raise HTTPException(status_code=502, detail="暂时无法连接公开搜索服务") from error
        if response.status_code in {401, 403, 429, 432, 433}:
            raise HTTPException(status_code=503, detail="公开搜索服务当前不可用，请检查 Tavily 配置或账户额度")
        if not response.is_success:
            raise HTTPException(status_code=502, detail="公开搜索服务暂时无法返回结果")
        try:
            source = response.json()
        except ValueError as error:
            raise HTTPException(status_code=502, detail="搜索服务返回了无法识别的数据") from error
        return {"query": payload.query, "provider": _PROVIDER, "results": _parse_results(source)}

    return router
