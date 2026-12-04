"""Report version comparisons and citation references in a pinned conversation."""

import re
from collections.abc import Callable

from .report_comparison import compare_reports
from .report_context import APPROVAL_PATTERN, SUMMARY_LIMIT


class ComparisonNotFound(LookupError):
    """The selected report cannot be compared from this session."""


_PREVIOUS = re.compile(r"上(?:一)?版|上一版本|前一版")
_VERSION = re.compile(r"第\s*([1-9][0-9]{0,5})\s*(?:版|个版本)|(?<![a-z0-9])v([1-9][0-9]{0,5})(?![a-z0-9])", re.I)
_COMPARE = re.compile(r"比较|对比|比对|相比|差异|区别|变化|新增|移除|变了|变动|变成|变为|改动|增加|减少")
_ORDINAL = re.compile(
    r"(?:(?:那么?|请问?)\s*)?(?:(?:展开|解释|查看|详述|看)(?:一下)?)?"
    r"第\s*([一二三四1234])\s*条(?:呢)?[。？?！!]?\Z"
)


def _reply(state: dict, report: dict, result: dict, comparison_id: str | None = None) -> dict:
    current = {**state, "turn_count": state["turn_count"] + 1}
    for key in ("last_citation_refs", "last_passage_ids", "comparison_report_id"):
        current.pop(key, None)
    current.update(last_citation_ids=[], skill={"name": "report-version-comparison", "version": "1.0.0"})
    if comparison_id is not None:
        current["comparison_report_id"] = comparison_id
    scope = f"{report['subject']} · 第 {report['version']} 版 · 截至 {report['window_end']}"
    summary = f"{scope}。已处理 {current['turn_count']} 轮，快照 {report['snapshot_id'][:12]}。"
    current["context_summary"] = summary[:SUMMARY_LIMIT]
    return {**result, "answer": f"{scope}\n{result['answer']}", "state": current, "context_summary": current["context_summary"]}


def _no_evidence(message: str) -> dict:
    return {"answer": message, "status": "no_evidence", "citations": []}


def answer_with_comparison(
    question: str,
    snapshot: dict,
    state: dict,
    detail: str,
    *,
    base: Callable,
    load_report: Callable[[str], dict | None],
    load_version: Callable[[str, int], dict | None],
    compare_report_id: str | None,
) -> dict:
    if not state.get("report_id"):
        if compare_report_id:
            raise ComparisonNotFound
        return base(question, snapshot, state, detail)

    report = snapshot["report"]
    current_version = report["version"]
    natural_comparison = bool(_COMPARE.search(question) and (_PREVIOUS.search(question) or _VERSION.search(question)))
    ordinal = _ORDINAL.fullmatch(question)
    prior = state.get("comparison_report_id")
    if compare_report_id and APPROVAL_PATTERN.search(question):
        return base(question, snapshot, state, detail)

    comparison = None
    if compare_report_id or (ordinal and prior):
        selected_id = compare_report_id or prior
        comparison = load_report(selected_id)
        if (
            comparison is None or comparison["event_id"] != report["event_id"]
            or comparison["version"] == current_version
        ):
            if compare_report_id:
                raise ComparisonNotFound
            return _reply(state, report, _no_evidence("当前无法读取该比较所用的报告。请重新选择可访问的版次。"))
    elif natural_comparison and not APPROVAL_PATTERN.search(question):
        versions = {int(match.group(1) or match.group(2)) for match in _VERSION.finditer(question)}
        if _PREVIOUS.search(question):
            versions.add(current_version - 1)
        other_versions = versions - {current_version}
        if len(other_versions) != 1:
            return _reply(state, report, _no_evidence("请指定一个与当前报告不同的版次，或使用版次选择器。"))
        version = other_versions.pop()
        comparison = load_version(report["event_id"], version) if version > 0 else None
        if comparison is None:
            return _reply(state, report, _no_evidence("同一事件下没有可用于比较的指定版次。"))
    else:
        if prior:
            state = {key: value for key, value in state.items() if key != "comparison_report_id"}
        return base(question, snapshot, state, detail)

    result = compare_reports(report, comparison)
    if ordinal and prior and not compare_report_id:
        token = ordinal.group(1)
        index = "一二三四".index(token) if token in "一二三四" else int(token) - 1
        if index >= len(result["citations"]):
            result = _no_evidence("上次比较没有这一条引用。请查看比较结果中的证据编号。")
        else:
            item = result["citations"][index]
            message = f"第 {item['report_version']} 版 · {item['source_record_id']}\n{item['excerpt']}"
            result = {"answer": message, "status": "answered", "citations": [item]}
    return _reply(state, report, result, comparison["report_id"])
