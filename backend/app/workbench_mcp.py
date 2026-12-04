"""Read-only MCP projection of the same authenticated workbench queries."""

import os
from contextvars import ContextVar
from typing import Any

from fastapi import HTTPException, Request
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from app.report_chat.report_context import search_report_evidence
from app.workbench_identity import Identity


def create_mcp(service, resolve_identity):
    actor = ContextVar[Identity]("workbench_mcp_actor")
    server = MCPServer("shangyu-evidence", instructions="Access report evidence in the authorized workspace.")

    @server.tool(structured_output=True)
    async def get_report(report_id: str) -> dict[str, Any]:
        """Read the specified report version and its frozen evidence."""
        try:
            return await run_in_threadpool(service.get_report, actor.get().workspace_id, report_id)
        except LookupError as exc:
            raise ValueError("报告不存在") from exc

    @server.tool(structured_output=True)
    async def search_evidence(report_id: str, query: str) -> list[dict[str, Any]]:
        """Find up to four cited excerpts in a frozen report, with PDF page locators when available."""
        if not query.strip() or len(query) > 200:
            raise ValueError("请输入 1 到 200 个字符的查找内容")
        report = await get_report(report_id)
        return await run_in_threadpool(search_report_evidence, query.strip(), report["evidence"], model=report["subject"])

    @server.tool(structured_output=True)
    async def get_evidence(report_id: str, evidence_id: str) -> dict[str, Any]:
        """Read a single evidence citation within the requested report."""
        report = await get_report(report_id)
        for item in report["evidence"]:
            if item["evidence_id"] == evidence_id:
                return item
        raise ValueError("证据不存在于当前报告")

    trusted_hosts = {"localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"}
    trusted_hosts.update(
        host.strip() for host in os.getenv("SHANGYU_MCP_ALLOWED_HOSTS", "").split(",") if host.strip()
    )
    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=sorted(trusted_hosts)),
    )

    async def protected_app(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        try:
            identity = await run_in_threadpool(resolve_identity, Request(scope))
        except HTTPException as error:
            response = JSONResponse({"detail": error.detail}, error.status_code, headers=error.headers)
            await response(scope, receive, send)
            return
        token = actor.set(identity)
        try:
            await app(scope, receive, send)
        finally:
            actor.reset(token)

    return server, protected_app
