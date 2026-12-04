"""Compare two already-authorized, immutable report evidence snapshots."""

from app.workbench.domain import is_verified_notice

from .report_context import EVIDENCE_LIMIT, EvidenceHit, _project

_RISK_NAMES = {
    "high": "高风险", "medium": "中风险", "low": "低风险", "unrated": "未评级",
}


def _evidence_by_source(report: dict) -> dict[tuple[str, str], dict]:
    # The workbench document registry is unique on source type and record ID within a workspace.
    # A feed amendment can change evidence_id, and a PDF amendment can keep evidence_id.
    return {(item["source_type"], item["source_record_id"]): item for item in report["evidence"]}


def _report_citation(document: dict, report: dict) -> dict:
    passages = document.get("passages") or []
    passage = passages[0] if passages else None
    hit = EvidenceHit(document, passage["text"] if passage else document["text"], passage)
    return {
        **_project(hit, report["subject"]),
        "report_id": report["report_id"],
        "report_version": report["version"],
    }


def _evidence_changes(older: dict, newer: dict) -> tuple[list[str], list[dict]]:
    before, after = _evidence_by_source(older), _evidence_by_source(newer)

    def priority(key: tuple[str, str]) -> tuple[bool, bool, tuple[str, str]]:
        verified_notice = is_verified_notice(before.get(key, {})) or is_verified_notice(after.get(key, {}))
        return not verified_notice, key[0] != "public_incident_report", key

    added = sorted(after.keys() - before.keys(), key=priority)
    removed = sorted(before.keys() - after.keys(), key=priority)
    revised = sorted((key for key in before.keys() & after.keys() if before[key] != after[key]), key=priority)
    lines = [f"证据快照 · 新增 {len(added)} 条、移除 {len(removed)} 条、修订 {len(revised)} 条。"]
    citations = []
    # Cover each change category first. Keeping revision pairs together lets the reader
    # open the actual evidence from both versions, even when a PDF keeps its evidence ID.
    groups = [
        [("新增", key, [(after[key], newer)]) for key in added],
        [("移除", key, [(before[key], older)]) for key in removed],
        [("修订", key, [(before[key], older), (after[key], newer)]) for key in revised],
    ]
    ordered = [group[0] for group in groups if group] + [item for group in groups for item in group[1:]]
    for label, key, sources in ordered:
        if len(citations) + len(sources) > EVIDENCE_LIMIT:
            continue
        numbers = []
        for document, report in sources:
            citations.append(_report_citation(document, report))
            numbers.append(f"第 {report['version']} 版 [{len(citations)}]")
        lines.append(f"- {label} · {key[1]}（{'、'.join(numbers)}）")
    if len(citations) < len(added) + len(removed) + 2 * len(revised):
        lines.append("以上列出部分变化，完整材料可在各版报告中查看。")
    return lines, citations


def compare_reports(first: dict, second: dict) -> dict:
    """Describe version changes based on the stored rule results and frozen evidence."""
    if first["event_id"] != second["event_id"] or first["version"] == second["version"]:
        raise ValueError("请选择同一事件的两个不同报告版本。")
    older, newer = sorted((first, second), key=lambda report: report["version"])
    old_risk, new_risk = older["risk"], newer["risk"]
    old_level, new_level = (_RISK_NAMES.get(risk.get("level"), "未知") for risk in (old_risk, new_risk))
    old_rule, new_rule = (risk.get("rule_version") for risk in (old_risk, new_risk))
    lines = [
        f"{newer['subject']} · 第 {older['version']} 版 → 第 {newer['version']} 版",
        f"风险等级 · {old_level} → {new_level}。",
    ]
    if old_rule and new_rule:
        lines.append(f"风险规则 · {old_rule} → {new_rule}。")
        if old_rule != new_rule:
            lines.append("两版使用了不同规则。现有快照无法单独确定规则与证据各自的影响。")
    else:
        lines.append("至少一版缺少规则版本记录，风险变化的原因需要进一步核对。")

    for key, label in (("official_notice_count", "已核验官方公告"), ("public_incident_count", "公开事故报告")):
        if key in old_risk and key in new_risk:
            lines.append(f"{label} · {old_risk[key]} → {new_risk[key]} 条。")
    for report in (older, newer):
        reasons = report["risk"].get("reasons")
        if reasons:
            lines.append(f"第 {report['version']} 版评分依据 · " + " ".join(reasons))

    changes, citations = _evidence_changes(older, newer)
    return {
        "answer": "\n".join([*lines, *changes]),
        "status": "answered" if old_rule and new_rule and "未知" not in (old_level, new_level) else "partial",
        "citations": citations,
    }
