"""Resolve numbered and chronological references in a report conversation."""

import re
from collections.abc import Callable

from ..workbench.domain import is_verified_notice
from .report_context import SUMMARY_LIMIT


_REFERENCE = re.compile(
    r"(?:请)?(?:(?:回到|展开|查看|解释)(?:一下)?\s*)?第\s*([1-9][0-9]{0,8})\s*轮"
    r"(?:的)?\s*第\s*([一二三四1234])\s*条(?:证据|引用)?(?:呢)?[。？?！!]?\Z"
)
_IMPLICIT_REFERENCE = re.compile(
    r"(?:请\s*)?(?:(?:找回|查看|回看|展开|重看|回到|给我看)(?:一下)?\s*)?"
    r"(?:本会话(?:里|中)?\s*)?(?P<order>最早|最先|第一次|最近|最后)\s*"
    r"(?:提到|引用|展示)(?:过)?的?\s*(?:(?:那|这)?(?:一)?[份条个]\s*)?"
    r"(?:(?P<verified_notice>(?:已核验(?:的)?\s*)?(?:官方)?(?:召回)?公告)|"
    r"(?P<public_incident_report>(?:公开(?:的)?)?(?:事故|事件)报告|消费者(?:事故)?报告))"
    r"(?:\s*(?:是哪(?:一)?[份条个]|是什么|呢))?\s*[。！!？?]*\Z"
)


def parse_reference(question: str) -> tuple[int, int] | None:
    match = _REFERENCE.fullmatch(question)
    if match is None:
        return None
    ordinal, number = match.groups()
    index = "一二三四".index(number) if number in "一二三四" else int(number) - 1
    return int(ordinal), index


def parse_implicit_reference(question: str) -> tuple[str, bool] | None:
    match = _IMPLICIT_REFERENCE.fullmatch(question)
    if match is None:
        return None
    kind = "verified_notice" if match["verified_notice"] else "public_incident_report"
    return kind, match["order"] in ("最早", "最先", "第一次")


def matches_history_source(citation: dict, kind: str) -> bool:
    if kind == "verified_notice":
        return citation.get("source_type") == "official_recall" and citation.get("official_notice_verified") is True
    return kind == "public_incident_report" and citation.get("source_type") == kind


def _resolve_citation(
    report: dict,
    citation: dict | None,
    load_report: Callable[[str], dict | None],
    source_kind: str | None = None,
) -> dict | None:
    if citation is None:
        return None
    source_id = citation.get("report_id", report["report_id"])
    if source_kind is not None and (source_id != report["report_id"] or not matches_history_source(citation, source_kind)):
        return None
    source = report if source_id == report["report_id"] else load_report(source_id)
    if source is None or source["event_id"] != report["event_id"]:
        return None
    if citation.get("report_version", source["version"]) != source["version"]:
        return None
    document = next((item for item in source["evidence"] if item["evidence_id"] == citation.get("evidence_id")), None)
    if document is None:
        return None
    if source_kind == "verified_notice" and not is_verified_notice(document):
        return None
    if source_kind == "public_incident_report" and document.get("source_type") != source_kind:
        return None
    locator = citation.get("locator")
    if locator and (
        locator["artifact_id"] != document.get("artifact_id")
        or locator["version_id"] != document.get("artifact_version_id")
        or not any(passage["passage_id"] == locator["passage_id"] for passage in document.get("passages", []))
    ):
        return None
    video_locator = citation.get("video_locator")
    if video_locator and (
        video_locator["video_sha256"] != document.get("video_sha256")
        or not any(
            video_locator["segment_id"] == f"video:{index}"
            and all(video_locator[key] == segment[key] for key in ("start_ms", "end_ms", "kind"))
            for index, segment in enumerate(document.get("video_segments", []))
        )
    ):
        return None
    return {**citation, "report_id": source_id, "report_version": source["version"]}


def _reply(
    report: dict,
    state: dict,
    answer: str,
    status: str,
    item: dict | None = None,
) -> dict:
    current = {**state, "turn_count": state["turn_count"] + 1}
    for key in ("comparison_report_id", "last_citation_refs", "last_passage_ids"):
        current.pop(key, None)
    current.update(last_citation_ids=[], skill={"name": "report-history-reference", "version": "1"})
    scope = f"{report['subject']} · 第 {report['version']} 版 · 截至 {report['window_end']}"
    summary = f"{scope}。已处理 {current['turn_count']} 轮，快照 {report['snapshot_id'][:12]}。"
    current["context_summary"] = summary[:SUMMARY_LIMIT]
    if item is not None and item["report_id"] == report["report_id"]:
        passage_id = (item.get("locator") or {}).get("passage_id") or (item.get("video_locator") or {}).get("segment_id")
        current["last_citation_ids"] = [item["evidence_id"]]
        current["last_citation_refs"] = [{"evidence_id": item["evidence_id"], "passage_id": passage_id}]
    return {
        "answer": f"{scope}\n{answer}", "state": current, "context_summary": current["context_summary"],
        "status": status, "citations": [item] if item is not None else [],
    }


def _describe_citation(ordinal: int, citation_index: int, item: dict) -> str:
    return (
        f"第 {ordinal} 轮的第 {citation_index + 1} 条证据 · "
        f"报告第 {item['report_version']} 版 · {item['source_record_id']}\n{item['excerpt']}"
    )


def answer_history_reference(
    report: dict,
    state: dict,
    ordinal: int,
    citation_index: int,
    citation: dict | None,
    load_report: Callable[[str], dict | None],
) -> dict:
    item = _resolve_citation(report, citation, load_report)
    if item is None:
        reference = f"第 {ordinal} 轮的第 {citation_index + 1} 条证据"
        return _reply(report, state, f"当前会话找不到可核对的{reference}。请检查历史轮次和引用编号。", "no_evidence")
    return _reply(report, state, _describe_citation(ordinal, citation_index, item), "answered", item)


def answer_implicit_history_reference(
    report: dict,
    state: dict,
    source_kind: str,
    earliest: bool,
    ordinal: int | None,
    citations: list[tuple[int, dict]],
    load_report: Callable[[str], dict | None],
) -> dict:
    source_label = "已核验官方公告" if source_kind == "verified_notice" else "公开事故报告"
    candidates: dict[str, tuple[int, dict]] = {}
    for index, citation in citations:
        item = _resolve_citation(report, citation, load_report, source_kind)
        if item is not None:
            candidates.setdefault(item["evidence_id"], (index, item))
    if ordinal is None or not candidates:
        return _reply(report, state, f"当前会话尚未引用可核对的{source_label}。", "no_evidence")
    if len(candidates) > 1:
        choices = "、".join(
            f"第 {index + 1} 条（{item['source_record_id']}）" for index, item in candidates.values()
        )
        return _reply(
            report, state,
            f"第 {ordinal} 轮引用了多项{source_label}，包括{choices}。请按轮次和引用编号选择一项。",
            "clarification_required",
        )
    index, item = next(iter(candidates.values()))
    order = "最早" if earliest else "最近"
    answer = f"本会话{order}引用的{source_label}在{_describe_citation(ordinal, index, item)}"
    return _reply(report, state, answer, "answered", item)
