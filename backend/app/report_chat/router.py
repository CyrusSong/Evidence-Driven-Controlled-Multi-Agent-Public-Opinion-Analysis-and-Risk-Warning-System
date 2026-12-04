"""Routes for evidence conversations in the local demo and shared workbench."""

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, StringConstraints

from ..workbench_identity import Identity
from .context import answer_question, initial_context, load_seed
from .history_reference import (
    answer_history_reference,
    answer_implicit_history_reference,
    parse_implicit_reference,
    parse_reference,
)
from .store import ConversationStore, RequestConflict, SessionBusy, SessionNotFound

DetailLevel = Literal["brief", "standard", "detailed"]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
RequestId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ReportLoader = Callable[[str, str], dict[str, Any] | None]
ReportVersionLoader = Callable[[str, str, int], dict[str, Any] | None]
ReportAvailability = Callable[[str, str], bool]
HistoryLimit = Annotated[int | None, Query(ge=1, le=100)]
HistoryBefore = Annotated[int | None, Query(ge=1, le=2_147_483_647)]
CatalogLimit = Annotated[int, Query(ge=1, le=50)]
CatalogBefore = Annotated[str | None, Query(min_length=1, max_length=160)]


class SessionCreate(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[Aa][0-9]{4}$")] | None = None
    as_of: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None = None
    report_id: UUID | None = None


class TurnCreate(BaseModel):
    request_id: RequestId
    question: Question
    compare_report_id: UUID | None = None


class PreferenceUpdate(BaseModel):
    detail_level: DetailLevel
    expires_in_days: Annotated[int, Field(ge=1, le=365)] | None = None


class PreferenceResponse(BaseModel):
    detail_level: DetailLevel | None


def local_identity() -> Identity:
    return Identity("local-demo", "local-demo", "analyst")


def _decode_catalog_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    try:
        fields = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(fields, list) or len(fields) != 2 or not all(isinstance(field, str) for field in fields):
            raise ValueError("Invalid cursor fields")
        updated_at, session_id = fields
        timestamp = datetime.fromisoformat(updated_at)
        if timestamp.tzinfo != UTC or timestamp.isoformat() != updated_at or str(UUID(session_id)) != session_id:
            raise ValueError("Invalid cursor values")
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail="无效的会话分页游标") from error
    return updated_at, session_id


def create_router(
    *,
    db_path: str | Path,
    fixture_path: str | Path,
    resolve_identity: Callable = local_identity,
    load_report: ReportLoader | None = None,
    load_report_version: ReportVersionLoader | None = None,
    report_available: ReportAvailability | None = None,
    mysql_url: str | None = None,
    selector=None,
) -> APIRouter:
    from .model_assist import make_answerer

    store = ConversationStore(db_path, mysql_url=mysql_url)
    answer = make_answerer(answer_turn, selector)
    router = APIRouter(prefix="/api/report-chat", tags=["report chat"])

    def scope(identity: Identity) -> str:
        if resolve_identity is local_identity:
            return "local-demo"
        return f"{identity.workspace_id}/{identity.user_id}"

    def require_report(report_id: str, workspace_id: str) -> None:
        if report_available is not None:
            available = report_available(report_id, workspace_id)
        else:
            available = load_report is not None and load_report(report_id, workspace_id) is not None
        if not available:
            raise HTTPException(status_code=404, detail="报告不存在或当前不可访问")

    @router.get("/sessions")
    def list_sessions(
        report_id: UUID, identity: Identity = Depends(resolve_identity),
        limit: CatalogLimit = 12, before: CatalogBefore = None,
    ):
        require_report(report_id.hex, identity.workspace_id)
        rows = store.list_sessions(report_id.hex, scope_id=scope(identity), limit=limit, before=_decode_catalog_cursor(before))
        sessions = rows[:limit]
        next_before = None
        if len(rows) > limit:
            last = sessions[-1]
            fields = json.dumps([last["updated_at"], last["session_id"]]).encode()
            next_before = base64.urlsafe_b64encode(fields).decode()
        return {"sessions": sessions, "next_before": next_before}

    @router.post("/sessions", status_code=201)
    def create_session(payload: SessionCreate, identity: Identity = Depends(resolve_identity), limit: HistoryLimit = None):
        if payload.report_id is None:
            snapshot = load_seed(fixture_path)
            try:
                state = initial_context(snapshot, model=payload.model, as_of=payload.as_of)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
        else:
            report_id = payload.report_id.hex
            snapshot = load_report(report_id, identity.workspace_id) if load_report else None
            if snapshot is None:
                raise HTTPException(status_code=404, detail="报告不存在")
            state = {
                "model": snapshot["subject"],
                "as_of": snapshot["retrieved_on"],
                "report_id": report_id,
                "last_citation_ids": [],
                "turn_count": 0,
            }
        return store.create_session(snapshot, state, scope_id=scope(identity), limit=limit)

    @router.get("/sessions/{session_id}")
    def read_session(
        session_id: UUID, identity: Identity = Depends(resolve_identity),
        limit: HistoryLimit = None, before: HistoryBefore = None,
    ):
        try:
            return store.read_session(
                str(session_id), scope_id=scope(identity), limit=limit, before=before,
                authorize_report=lambda report_id: require_report(report_id, identity.workspace_id),
            )
        except SessionNotFound as error:
            raise HTTPException(status_code=404, detail="会话不存在") from error

    @router.post("/sessions/{session_id}/turns")
    def create_turn(
        session_id: UUID, payload: TurnCreate, identity: Identity = Depends(resolve_identity), limit: HistoryLimit = None,
    ):
        from .comparison_chat import ComparisonNotFound, answer_with_comparison

        compare_report_id = payload.compare_report_id.hex if payload.compare_report_id else None
        session_key = str(session_id)
        actor_scope = scope(identity)
        reference = parse_reference(payload.question) if compare_report_id is None else None
        implicit = parse_implicit_reference(payload.question) if compare_report_id is None else None

        def load_comparison(report_id: str) -> dict[str, Any] | None:
            snapshot = load_report(report_id, identity.workspace_id) if load_report else None
            return snapshot["report"] if snapshot is not None else None

        def load_version(event_id: str, version: int) -> dict[str, Any] | None:
            return load_report_version(identity.workspace_id, event_id, version) if load_report_version else None

        def answer_in_session(question, snapshot, state, detail):
            if reference is not None and state.get("report_id"):
                ordinal, citation_index = reference
                citation = store.read_turn_citation(session_key, ordinal, citation_index, scope_id=actor_scope)
                return answer_history_reference(snapshot["report"], state, ordinal, citation_index, citation, load_comparison)
            if implicit is not None and state.get("report_id"):
                source_kind, earliest = implicit
                bounds = state["citation_history"].get(source_kind, {})
                ordinal = bounds.get("first" if earliest else "last")
                citations = store.read_turn_citations(session_key, ordinal, scope_id=actor_scope) if ordinal else []
                return answer_implicit_history_reference(
                    snapshot["report"], state, source_kind, earliest, ordinal, list(enumerate(citations)), load_comparison,
                )
            return answer_with_comparison(
                question, snapshot, state, detail, base=answer, load_report=load_comparison,
                load_version=load_version, compare_report_id=compare_report_id,
            )

        try:
            return store.add_turn(
                session_key, payload.request_id, payload.question, answer_in_session,
                scope_id=actor_scope, compare_report_id=compare_report_id, limit=limit,
                authorize_report=lambda report_id: require_report(report_id, identity.workspace_id),
            )
        except SessionNotFound as error:
            raise HTTPException(status_code=404, detail="会话不存在") from error
        except ComparisonNotFound as error:
            raise HTTPException(status_code=404, detail="所选报告版本不可比较") from error
        except SessionBusy as error:
            raise HTTPException(status_code=409, detail="聊天状态已更新，请重试") from error
        except RequestConflict as error:
            raise HTTPException(status_code=409, detail="该请求 ID 已用于不同的提问或报告版本") from error

    @router.delete("/sessions/{session_id}", status_code=204)
    def delete_session(session_id: UUID, identity: Identity = Depends(resolve_identity)):
        try:
            store.delete_session(str(session_id), scope_id=scope(identity))
        except SessionNotFound as error:
            raise HTTPException(status_code=404, detail="会话不存在") from error
        return Response(status_code=204)

    @router.get("/preferences", response_model=PreferenceResponse)
    def read_preferences(identity: Identity = Depends(resolve_identity)):
        return {"detail_level": store.read_detail_level(scope_id=scope(identity))}

    @router.put("/preferences", response_model=PreferenceResponse)
    def update_preferences(payload: PreferenceUpdate, identity: Identity = Depends(resolve_identity)):
        store.set_detail_level(
            payload.detail_level,
            scope_id=scope(identity),
            expires_in_days=payload.expires_in_days,
        )
        return {"detail_level": payload.detail_level}

    @router.delete("/preferences", response_model=PreferenceResponse)
    def delete_preferences(identity: Identity = Depends(resolve_identity)):
        store.clear_detail_level(scope_id=scope(identity))
        return {"detail_level": None}

    return router


def answer_turn(question: str, snapshot: dict, state: dict, detail_level: str) -> dict:
    if state.get("report_id"):
        from .report_context import answer_from_report

        return answer_from_report(question, snapshot, state, detail_level=detail_level)
    return answer_question(question, snapshot, state, detail_level=detail_level)
