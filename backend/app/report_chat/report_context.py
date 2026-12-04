"""Build bounded follow-up context from a frozen, authorized report."""

import re
from dataclasses import dataclass, replace
from typing import Any

from app.workbench.domain import is_verified_notice

from .context import APPROVAL_PATTERN, REFERENCE_PATTERN
from .evidence import citation
from .report_search import (
    TEMPERATURE_QUESTION,
    TEMPERATURE_VALUE,
    MatchedText,
    SearchTerm,
    explicit_reference,
    match_text,
    preferred_passages,
    query_terms,
    question_clauses,
    regulatory_intent,
    search_form,
)
from .skills import run_skill

EVIDENCE_LIMIT = 4
MAX_QUERY_CLAUSES = 8
SUMMARY_LIMIT = 285
REQUESTED_SECTION_BONUS = 18
RATING_PATTERN = re.compile(r"评级|等级|分级|分数|评分|风险(情况|有多大|怎么样|高吗)")
RISK_EXPLANATION_PATTERN = re.compile(
    r"风险(?:结论|判定|研判|依据)|[高中低]风险(?:的)?(?:依据|原因)|"
    r"(?:为什么|为何).{0,14}(?:[高中低]风险|风险(?:是|较|偏|这么)[高中低]|未评级)|"
    r"(?:解释|说明|查看).{0,8}(?:[高中低]风险|风险依据)"
)
INCIDENT_OVERVIEW_PATTERN = re.compile(
    r"\s*(?:请\s*)?(?:(?:本版(?:报告)?|当前(?:报告)?|这份报告)(?:中|的|里)?\s*)?"
    r"(?:(?:查看|显示|列出|查找|看一下|有哪些|有没有|有多少|有几(?:条|份)|是否有|有)\s*)?"
    r"(?:本版(?:报告)?(?:中|的|里)?\s*)?(?:公开(?:的)?(?:事故|事件)报告|消费者(?:的)?(?:事故)?报告)"
    r"(?:有哪些|有几(?:条|份)|有多少|吗)?[？?。！!\s]*"
)
EVIDENCE_SCOPE_COMMAND = re.compile(
    r"(?:请\s*)?(?:(?:更正|纠正)\s*[：:]?\s*(?:后续|以后|接下来|从现在起)?|后续|以后|接下来|从现在起)"
    r"\s*(?:改为|恢复)?\s*(?:只|仅)?(?:查看|检索|看)\s*"
    r"(?:(?P<public_incident_report>公开(?:事故|事件)报告|消费者(?:事故)?报告)|"
    r"(?P<verified_notice>(?:已核验(?:的)?\s*)?官方(?:召回)?公告)|(?P<all>全部(?:的)?证据|所有(?:的)?证据))"
    r"[。！!\s]*"
)
EVIDENCE_SCOPE_LABELS = {
    "public_incident_report": "公开事故报告",
    "verified_notice": "已核验官方公告",
    "all": "全部证据",
}
RISK_LABELS = {"high": "高风险", "medium": "中风险", "low": "低风险", "unrated": "未评级"}
VERBATIM_PATTERN = re.compile(r"逐字|原文")
OFFICIAL_QUERY = re.compile(r"官方|\bofficial\b", re.IGNORECASE)
MISSING_PDF_GLYPH = re.compile(r"\(cid:\d+\)")
ORDINAL = re.compile(r"第\s*([一二三四1234])\s*条")
FOLLOW_UP = re.compile(rf"{REFERENCE_PATTERN.pattern}|{ORDINAL.pattern}|这[三四]条")
REFERENCE_VERBS = re.compile(r"展开|详细(?:说说|说明)?|解释|重新")
SHARED_MODEL = re.compile(
    r"^\s*(?:(?:请问|请查找|请找|请帮我|查询|关于)\s*)?(?:型号\s*)?"
    r"(?P<zh>[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*)\s*的"
    r"|^\s*for\s+(?P<en>[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*)\s*[,，]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EvidenceHit:
    document: dict
    text: str
    passage: dict | None = None
    match: MatchedText = MatchedText()
    video_index: int | None = None

    @property
    def key(self) -> tuple[str, str | None]:
        if self.video_index is not None:
            return self.document["evidence_id"], f"video:{self.video_index}"
        return self.document["evidence_id"], self.passage["passage_id"] if self.passage else None

    @property
    def verbatim(self) -> bool:
        return self.document["text_kind"] == "original" or (
            self.passage is not None and self.passage.get("extraction", "pdf_text") == "pdf_text"
            and not MISSING_PDF_GLYPH.search(self.text)
        )


def _find_passage(
    document: dict, terms: list[SearchTerm], former: str | None, needs_temperature: bool, *, strict: bool = False,
    intent: str | None = None,
) -> EvidenceHit | None:
    source_id = search_form(document["source_record_id"])
    identifiers = " ".join([source_id, *map(search_form, document["models"])])
    if video := document.get("video_segments"):
        candidates = []
        for index, segment in enumerate(video):
            if former is not None and former != f"video:{index}":
                continue
            text = segment["text"]
            match = MatchedText()
            if not needs_temperature or TEMPERATURE_VALUE.search(search_form(text)):
                match = match_text(text, terms, identifiers, from_ocr=segment["kind"] == "ocr", strict_coverage=strict)
            candidates.append(EvidenceHit(document, text, match=match, video_index=index))
        return max(candidates, key=lambda item: item.match.score, default=None)
    passages = document.get("passages") or []

    def hit(passage: dict | None) -> EvidenceHit:
        text = passage["text"] if passage else document["text"]
        match = MatchedText()
        if not needs_temperature or TEMPERATURE_VALUE.search(search_form(text)):
            scoped_identifiers = source_id if passage and passage.get("kind") == "table_row" else identifiers
            match = match_text(text, terms, scoped_identifiers, from_ocr=bool(
                passage and passage.get("extraction") == "ocr"
            ), strict_coverage=strict)
        return EvidenceHit(document, text, passage, match)

    if former is not None:
        passage = next((item for item in passages if item["passage_id"] == former), None)
        return hit(passage) if passage else None
    if not passages:
        return hit(None)
    preferred = preferred_passages(passages, intent)

    def rank(candidate: EvidenceHit) -> int:
        score = candidate.match.score
        if score and candidate.key[1] in preferred:
            score += REQUESTED_SECTION_BONUS
        return score

    return max((hit(item) for item in passages), key=rank)


def _excerpt(text: str, match: MatchedText, limit: int) -> str:
    if len(text) <= limit:
        return text
    limit -= 2  # Reserve space for ellipses.
    start = max(0, match.start - max(0, limit - match.length) // 3)
    start = min(start, len(text) - limit)
    end = start + limit
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _project(hit: EvidenceHit, model: str) -> dict:
    document = hit.document
    item = citation(document, model)
    item["evidence_id"] = document["evidence_id"]
    item["applicability"] = "report_snapshot"
    item["excerpt"] = _excerpt(hit.text, hit.match, 950)
    if hit.video_index is not None:
        segment = document["video_segments"][hit.video_index]
        item["video_locator"] = {
            "segment_id": f"video:{hit.video_index}", "video_sha256": document["video_sha256"],
            **{key: segment[key] for key in ("start_ms", "end_ms", "kind")},
        }
    if card := document.get("search_card"):
        item["search_card"] = card
    if hit.passage and document.get("artifact_id") and document.get("artifact_version_id"):
        item["locator"] = {
            "artifact_id": document["artifact_id"], "version_id": document["artifact_version_id"],
            **{name: hit.passage[name] for name in ("passage_id", "page", "bbox", "heading")},
            "extraction": hit.passage.get("extraction", "pdf_text"),
            "font_mapping_warning": bool(MISSING_PDF_GLYPH.search(hit.text)),
        }
    return item


def _browse_document(document: dict) -> EvidenceHit:
    # A document-wide answer can link to the first extracted passage for inspection.
    return _find_passage(document, [], None, False) or EvidenceHit(document, document["text"])


def _public_incidents(documents: list[dict]) -> list[dict]:
    return [document for document in documents if document["source_type"] == "public_incident_report"]


def _filter_documents(documents: list[dict], evidence_scope: str | None) -> list[dict]:
    if evidence_scope == "public_incident_report":
        return _public_incidents(documents)
    if evidence_scope == "verified_notice":
        return [document for document in documents if is_verified_notice(document)]
    return documents


def _explain_risk(report: dict, documents: list[dict]) -> tuple[str, list[EvidenceHit], str]:
    risk = report.get("risk") or {}
    level = risk.get("level")
    rule_version = risk.get("rule_version")
    reasons = risk.get("reasons") or []
    lines = [f"本版规则评分为{RISK_LABELS.get(level, '未记录')}。"]
    if rule_version:
        lines.append(f"评分规则版本 {rule_version}。")
    if reasons:
        lines.extend(["", "报告生成时保存的评分依据", *(f"- {reason}" for reason in reasons)])
    if not documents:
        lines.extend(["", "本版快照没有可引用的证据。"])
        return "\n".join(lines), [], "no_evidence" if level in (None, "unrated") else "partial"

    official, incidents, other = [], [], []
    for document in documents:
        if is_verified_notice(document):
            official.append(document)
        elif document["source_type"] == "public_incident_report":
            incidents.append(document)
        else:
            other.append(document)
    lines.extend(["", f"快照含 {len(official)} 份已核验召回公告、{len(incidents)} 条公开事故报告和 {len(other)} 条其他材料。"])
    if incidents:
        lines.append("公开事故报告记录提交者陈述，具体经过仍需核查。")
    if official:
        lines.append("具体设备是否适用召回，仍需核对公告中的型号、市场与批次。")

    saved_counts = (
        ("evidence_count", len(documents)),
        ("official_notice_count", len(official)),
        ("public_incident_count", len(incidents)),
    )
    known_rule = rule_version == "workbench-risk-v1"
    missing_basis = (
        known_rule and ((level == "high" and not official) or (level == "medium" and len(incidents) < 2))
    ) or any(key in risk and risk[key] != observed for key, observed in saved_counts)
    can_link_basis = known_rule and bool(reasons) and not missing_basis
    official_label = "高风险规则所用的已核验召回公告" if can_link_basis and level == "high" else "已核验召回公告"
    incident_label = "达到复核门槛的公开事故报告" if can_link_basis and level == "medium" else "公开事故报告线索"
    # Reserve one citation for the public report category if both main categories are present.
    official_display = official[: EVIDENCE_LIMIT - int(bool(incidents))]
    incident_display = incidents[: EVIDENCE_LIMIT - len(official_display)]
    other_display = other[: EVIDENCE_LIMIT - len(official_display) - len(incident_display)] if not official else []
    hits: list[EvidenceHit] = []
    for group, label in ((official_display, official_label), (incident_display, incident_label),
                         (other_display, "快照中的其他材料")):
        for document in group:
            hits.append(_browse_document(document))
            lines.append(f"[{len(hits)}] {label} · {document['source_record_id']}")
    if len(hits) < len(documents):
        lines.append("其余材料可在本版报告的证据列表查看。")

    if missing_basis:
        lines.append("冻结评分记录与可核对的材料未完全对应，请复核证据快照。")
    return "\n".join(lines), hits, "answered" if reasons and not missing_basis else "partial"


def _explicit_documents(question: str, documents: list[dict]) -> list[dict]:
    return [doc for doc in documents if explicit_reference(question, doc["evidence_id"])
            or explicit_reference(question, doc["source_record_id"])]


def _browse_source(question: str, explicit: list[dict]) -> bool:
    remaining = search_form(question)
    for doc in explicit:
        for field in ("evidence_id", "source_record_id"):
            remaining = re.sub(re.escape(search_form(doc[field])), " ", remaining, flags=re.IGNORECASE)
    return not query_terms(remaining)


def _follow_up_hits(question: str, documents: list[dict], state: dict, limit: int) -> list[EvidenceHit]:
    by_id = {doc["evidence_id"]: doc for doc in documents}
    refs = state.get("last_citation_refs")
    if refs is None:
        legacy = state.get("last_passage_ids", {})
        refs = [{"evidence_id": key, "passage_id": legacy.get(key)} for key in state.get("last_citation_ids", [])]
    ordinal = ORDINAL.search(question)
    if ordinal:
        position = "一二三四".index(ordinal[1]) if ordinal[1] in "一二三四" else int(ordinal[1]) - 1
        refs = refs[position:position + 1]
    remaining = REFERENCE_VERBS.sub(" ", FOLLOW_UP.sub(" ", question))
    terms = query_terms(remaining)
    needs_temperature = TEMPERATURE_QUESTION.search(search_form(remaining)) is not None
    official_requested = OFFICIAL_QUERY.search(remaining) is not None
    hits = []
    for ref in refs[:limit]:
        document = by_id.get(ref["evidence_id"])
        if document is None or (official_requested and not is_verified_notice(document)):
            continue
        hit = _find_passage(document, terms, ref["passage_id"], needs_temperature)
        if hit and (hit.match.score or not (terms or needs_temperature)):
            if not terms and ref.get("length"):
                hit = replace(hit, match=MatchedText(start=ref["start"], length=ref["length"]))
            hits.append(hit)
    return hits


def _ranked_hits(
    question: str, documents: list[dict], terms: list[SearchTerm], *, verbatim: bool, strict: bool = False,
) -> list[EvidenceHit]:
    explicit = _explicit_documents(question, documents)
    if not strict and INCIDENT_OVERVIEW_PATTERN.fullmatch(question):
        return [_browse_document(document) for document in _public_incidents(documents)]
    official_requested = OFFICIAL_QUERY.search(question) is not None
    publication_overview = not terms and any(word in question for word in ("召回", "公告"))
    overview = not terms and any(word in question for word in ("报告", "证据", "线索", "材料", "依据"))
    pool = explicit or documents
    if official_requested or publication_overview:
        pool = [doc for doc in pool if is_verified_notice(doc)]
    source_browse = bool(explicit and _browse_source(question, explicit))
    needs_temperature = TEMPERATURE_QUESTION.search(search_form(question)) is not None
    intent = regulatory_intent(question)
    hits = [_find_passage(doc, terms, None, needs_temperature, strict=strict, intent=intent) for doc in pool]
    candidates = [hit for hit in hits if hit is not None]
    if not strict and not needs_temperature and (
        source_browse or (not terms and (official_requested or publication_overview or overview))
    ):
        return candidates
    ranked = sorted((hit for hit in candidates if hit.match.score), key=lambda hit: -hit.match.score)
    if not ranked and intent == "discussion" and terms:
        original_terms = query_terms(question, keep_section_words=True)
        if original_terms != terms:
            fallback = [_find_passage(doc, original_terms, None, needs_temperature, strict=strict) for doc in pool]
            ranked = sorted((hit for hit in fallback if hit and hit.match.score), key=lambda hit: -hit.match.score)
    if not ranked and official_requested and verbatim and not any(term.identifier for term in terms):
        return [hit for hit in candidates if hit.document["text_kind"] not in {"original", "pdf_extracted"}]
    return ranked


def _select_evidence(
    question: str, documents: list[dict], state: dict, *, verbatim: bool, limit: int,
) -> tuple[list[EvidenceHit], list[str]]:
    explicit = _explicit_documents(question, documents)
    if not explicit and FOLLOW_UP.search(question):
        return _follow_up_hits(question, documents, state, limit), []
    clauses = question_clauses(question)
    if len(clauses) < 2:
        return _ranked_hits(question, documents, query_terms(question), verbatim=verbatim)[:limit], []

    pool = explicit or documents
    shared = SHARED_MODEL.search(search_form(question))
    shared_terms = [term for term in query_terms(shared["zh"] or shared["en"]) if term.identifier] if shared else []
    if OFFICIAL_QUERY.search(question):
        pool = [doc for doc in pool if is_verified_notice(doc)]
    chosen: dict[tuple[str, str | None], EvidenceHit] = {}
    uncovered = []
    for clause, terms in clauses[:MAX_QUERY_CLAUSES]:
        if shared_terms and not any(term.identifier for term in terms):
            terms = [*terms, *shared_terms]
        hits = _ranked_hits(clause, pool, terms, verbatim=verbatim, strict=True)
        hit = next((item for item in hits if not verbatim or item.verbatim), None)
        if hit and (len(chosen) < limit or hit.key in chosen):
            chosen.setdefault(hit.key, hit)
        else:
            uncovered.append(clause)
    if len(clauses) > MAX_QUERY_CLAUSES:
        uncovered.append("超出本轮检索上限的其余部分")
    return list(chosen.values()), uncovered


def search_report_evidence(
    question: str, documents: list[dict], *, model: str, limit: int = EVIDENCE_LIMIT,
) -> list[dict]:
    """Project citations from documents already scoped to the caller's frozen report."""
    limit = min(EVIDENCE_LIMIT, max(0, limit))
    if not limit:
        return []
    hits, _ = _select_evidence(question, documents, {}, verbatim=False, limit=limit)
    return [_project(hit, model) for hit in hits]


def answer_from_report(
    question: str, snapshot: dict[str, Any], state: dict[str, Any], *, detail_level: str,
) -> dict[str, Any]:
    report = snapshot["report"]
    documents = snapshot["documents"]
    evidence_scope = state.get("evidence_scope")
    scoped_documents = _filter_documents(documents, evidence_scope)
    scope_command = EVIDENCE_SCOPE_COMMAND.fullmatch(question)
    current = dict(state)
    current["turn_count"] += 1
    current.pop("skill", None)
    scope = f"{report['subject']} · 第 {report['version']} 版 · 截至 {report['window_end']}"
    summary = f"{scope}。已处理 {current['turn_count']} 轮，快照 {report['snapshot_id'][:12]}。"
    current["context_summary"] = summary[:SUMMARY_LIMIT]
    hits: list[EvidenceHit] = []
    approval_requested = APPROVAL_PATTERN.search(question)
    skill_result = None if approval_requested or scope_command else run_skill(question, snapshot)

    if approval_requested:
        body, status = "请在审核区由有权限的审核员操作当前版本。", "out_of_scope"
    elif scope_command:
        evidence_scope = scope_command.lastgroup
        label = EVIDENCE_SCOPE_LABELS[evidence_scope]
        current.update(evidence_scope=evidence_scope, evidence_scope_turn=current["turn_count"], last_citation_ids=[])
        current.pop("last_citation_refs", None)
        current.pop("last_passage_ids", None)
        current["skill"] = {"name": "set-report-evidence-scope", "version": "1"}
        body, status = f"本会话后续证据检索范围已设为{label}。", "answered"
    elif skill_result is not None:
        body, selected, status, skill = skill_result
        hits = [EvidenceHit(doc, doc["text"]) for doc in selected[:EVIDENCE_LIMIT]]
        current["skill"] = {"name": skill.name, "version": skill.version}
    elif not VERBATIM_PATTERN.search(question) and (
        RATING_PATTERN.search(question) or RISK_EXPLANATION_PATTERN.search(question)
        or ("风险" in question and not query_terms(question))
    ):
        body, hits, status = _explain_risk(report, documents)
        current["skill"] = {"name": "explain-report-risk", "version": "1"}
    elif INCIDENT_OVERVIEW_PATTERN.fullmatch(question):
        incidents = _public_incidents(scoped_documents)
        hits = [_browse_document(document) for document in incidents[:EVIDENCE_LIMIT]]
        if hits:
            body = "\n".join([
                f"本版快照有 {len(incidents)} 条公开事故报告。以下为提交者陈述，具体经过仍需核查。",
                *(f"[{index}] {hit.document['source_record_id']} · {hit.document['published_at']}"
                  for index, hit in enumerate(hits, 1)),
            ])
            if len(incidents) > len(hits):
                body += "\n其余记录可在本版报告的证据列表查看。"
            status = "answered"
        else:
            body, status = "当前检索范围内没有公开事故报告。", "no_evidence"
        current["skill"] = {"name": "list-public-incident-reports", "version": "1"}
    else:
        verbatim = VERBATIM_PATTERN.search(question) is not None
        hits, uncovered = _select_evidence(question, scoped_documents, state, verbatim=verbatim, limit=EVIDENCE_LIMIT)
        originals = [hit for hit in hits if not verbatim or hit.verbatim]
        if hits and not originals:
            if any(hit.video_index is not None for hit in hits):
                body = "本版保存了带时间码的识别文本。请按引用时间核对原视频。"
            elif any(hit.passage for hit in hits):
                body = "请通过下方 PDF 原页或来源链接核对原文。"
            else:
                body = "本版快照记录了证据摘要。请通过下方来源链接核对原文。"
            status = "no_evidence"
        elif originals:
            hits = originals
            lines = []
            for index, hit in enumerate(hits, 1):
                snippet = _excerpt(hit.text, hit.match, 350 if detail_level == "detailed" else 170)
                location = f" · PDF 第 {hit.passage['page']} 页" if hit.passage else ""
                if hit.video_index is not None:
                    segment = hit.document["video_segments"][hit.video_index]
                    location = f" · 视频 {segment['start_ms'] / 1000:.1f}–{segment['end_ms'] / 1000:.1f} 秒"
                lines.append(f"[{index}] {hit.document['published_at']}{location} · {snippet}")
            body = ("本版证据\n" if detail_level == "brief" else "以下为本版报告快照中的材料。\n") + "\n".join(lines)
            status = "partial" if uncovered else "answered"
        else:
            body, status = "本版快照中没有符合当前问题的证据。", "no_evidence"
        if uncovered:
            body += "\n\n本轮未找到足够证据的部分\n" + "\n".join(f"- {clause[:160]}" for clause in uncovered)
        if evidence_scope in ("public_incident_report", "verified_notice"):
            body = f"当前证据检索范围为{EVIDENCE_SCOPE_LABELS[evidence_scope]}。\n{body}"

    if hits:
        current["last_citation_refs"] = [
            {"evidence_id": hit.key[0], "passage_id": hit.key[1],
             "start": hit.match.start, "length": hit.match.length}
            for hit in hits
        ]
        current["last_citation_ids"] = list(dict.fromkeys(hit.key[0] for hit in hits))
        legacy = {}
        for key, passage in (hit.key for hit in hits):
            if passage is not None:
                legacy.setdefault(key, passage)
        current["last_passage_ids"] = legacy
    citations = [_project(hit, current["model"]) for hit in hits]
    warnings = dict.fromkeys(item["source_warning"] for item in citations if item.get("source_warning"))
    if warnings:
        body += "\n\n" + "\n".join(warnings)
    return {
        "answer": f"{scope}\n{body}",
        "citations": citations,
        "state": current,
        "context_summary": current["context_summary"],
        "status": status,
    }
