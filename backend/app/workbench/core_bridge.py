from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from .domain import AnalysisInput, AnalysisResult, CoreArtifacts, offline_analysis

_MAX_POLL_SECONDS = 5.0


class LegacyResearchRunner:
    """Run the existing Insight, Media, Host and Report workflow on a configured sidecar."""

    def __init__(
        self, base_url: str, *, timeout_seconds: float = 180, poll_seconds: float = 1,
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        origin = urlsplit(base_url)
        if (
            origin.scheme not in {"http", "https"} or not origin.hostname or origin.username is not None
            or origin.query or origin.fragment or origin.path not in {"", "/"}
        ):
            raise ValueError("Core research URL must be a configured HTTP(S) origin")
        if not 0 < timeout_seconds <= 240 or poll_seconds <= 0:
            raise ValueError("Core research requires a bounded timeout and positive poll interval")
        self._origin = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._poll = min(poll_seconds, _MAX_POLL_SECONDS)
        self._transport = transport
        self._sleep = sleep

    def __call__(self, inputs: AnalysisInput) -> AnalysisResult:
        try:
            artifacts = self._research_core(inputs)
        except (TimeoutError, httpx.TimeoutException):
            report = offline_analysis(inputs)
            return report.model_copy(update={
                "mode": "frozen_evidence_only",
                "summary": f"{report.summary}\n\n原引擎补查未在时限内完成。本报告仅依据提交任务时冻结的证据快照。",
            })
        return offline_analysis(inputs).model_copy(update={"mode": "original_core_supplement", "core_artifacts": artifacts})

    def _research_core(self, inputs: AnalysisInput) -> CoreArtifacts:
        deadline = time.monotonic() + self._timeout
        event = inputs.event
        query = (
            f"专题主体：{event['subject']}\n主题：{event['theme']}\n"
            f"时间范围：{event['window_start']} 至 {event['window_end']}。请注明材料公开日期和证据缺口。"
        )
        with httpx.Client(
            base_url=self._origin, transport=self._transport, trust_env=False, follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as client:
            start = self._request(client, deadline, "POST", "/api/research", json={"query": query}).json()
            task_id = self._safe_id(start["task_id"])
            task_params = {"task_id": task_id}
            poll_delay = self._poll
            while True:
                response = self._request(client, deadline, "GET", "/api/report/status", params=task_params)
                if response.json()["prepared"] is True:
                    break
                poll_delay = self._wait(deadline, poll_delay)

            evidence = self._request(client, deadline, "GET", "/api/research/results", params=task_params).json()
            if not all(isinstance(evidence["results"].get(role), str) for role in ("insight", "media")):
                raise ValueError("Core research did not return both role reports")
            host = self._request(client, deadline, "GET", "/api/host/discussion", params=task_params).json()
            generation = self._request(client, deadline, "POST", "/api/report/generate", json=task_params).json()
            generation_id = self._safe_id(generation["generation_id"])
            poll_delay = self._poll
            while True:
                report = self._request(
                    client, deadline, "GET", f"/api/report/download/{generation_id}/md",
                    allow_conflict=True,
                )
                if report.is_success:
                    break
                if report.json().get("detail") != "报告尚未完成":
                    report.raise_for_status()
                poll_delay = self._wait(deadline, poll_delay)

        return CoreArtifacts(
            task_id=task_id, generation_id=generation_id,
            host_discussion_count=len(host["discussion_records"]),
            markdown=report.text[:24_000],
        )

    @staticmethod
    def _safe_id(value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("Core research returned an invalid identifier")
        return value

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Core research timed out")
        return remaining

    def _wait(self, deadline: float, delay: float) -> float:
        self._sleep(min(delay, self._remaining(deadline)))
        return min(delay * 2, _MAX_POLL_SECONDS)

    def _request(
        self, client: httpx.Client, deadline: float, method: str, path: str,
        *, allow_conflict: bool = False, **kwargs,
    ) -> httpx.Response:
        retry_delay = self._poll
        while True:
            try:
                response = client.request(method, path, timeout=min(10, self._remaining(deadline)), **kwargs)
                break
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if method != "GET":
                    raise
                retry_delay = self._wait(deadline, retry_delay)
        if not allow_conflict or response.status_code != 409:
            response.raise_for_status()
        return response
