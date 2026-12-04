"""Deterministic report Q&A over a frozen CPSC fixture."""

import json
import re
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .evidence import Evidence, citation, select_evidence, split_evidence

MODEL_PATTERN = re.compile(r"(?<![A-Za-z0-9])A[0-9]{4}(?![A-Za-z0-9])", re.IGNORECASE)
DATE_PATTERN = re.compile(r"(?<!\d)(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})(?:\s*日)?(?!\d)")
MONTH_PATTERN = re.compile(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月")
APPROVAL_PATTERN = re.compile(r"审批|批准|对外发布|发布预警|发预警|上报|升级.{0,4}风险|标[成为].{0,2}高风险")
COMPARE_PATTERN = re.compile(r"对比|比较|差异|变化|前后|以前.{0,10}现在")
REFERENCE_PATTERN = re.compile(r"上一轮|上一个|上次|刚才|这条|这两[条份]|那条|那份|第一条|第二条|第三条|第\s*[123]\s*条")
OTHER_MODEL_PATTERN = re.compile(r"同品牌|其他型号|别的型号|不同型号|错型号|反例")
IMAGE_PATTERN = re.compile(r"图片|照片|图像|配图|截图|图文|OCR", re.IGNORECASE)
RECALL_PATTERN = re.compile(r"召回|公告|官方|是否覆盖|序列号|SN\b", re.IGNORECASE)
INCIDENT_PATTERN = re.compile(r"提交|公众|消费者|报告|事故|事件|关键词|起火|冒烟|过热|火灾")
OUTSIDE_EVIDENCE_PATTERN = re.compile(r"伤亡|死亡|致死|受伤人数|伤害人数|受伤了吗|就医|实际发生率|发生概率|赔偿|全网|国内|中国|欧盟")
OVERVIEW_PATTERN = re.compile(r"证据|线索|分析|摘要|情况|材料|有哪些")


def load_seed(path: str | Path) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8-sig") as source:
        return json.load(source)


def initial_context(
    seed: dict[str, Any], *, model: str | None = None, as_of: str | None = None
) -> dict[str, Any]:
    selected_model = (model if model is not None else "A1263").strip().upper()
    if MODEL_PATTERN.fullmatch(selected_model) is None:
        raise ValueError("model 必须是 A 加四位数字")
    selected_date = as_of if as_of is not None else seed["retrieved_on"]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected_date) is None:
        raise ValueError("as_of 必须是 YYYY-MM-DD")
    selected_date = date.fromisoformat(selected_date).isoformat()
    return {
        "model": selected_model,
        "as_of": selected_date,
        "previous_as_of": None,
        "last_citation_ids": [],
        "turn_count": 0,
    }


def answer_question(
    question: str,
    seed: dict[str, Any],
    state: dict[str, Any] | None = None,
    *,
    model: str | None = None,
    as_of: str | None = None,
    detail_level: str = "standard",
) -> dict[str, Any]:
    """Answer one turn and return JSON-serializable state for the next turn."""
    current = dict(state) if state is not None else initial_context(seed)
    question = question.strip()
    models = list(dict.fromkeys(match.upper() for match in MODEL_PATTERN.findall(question)))
    if not question or (model is None and len(models) > 1):
        return _reply(current, "请指定要查询的一个型号和具体问题。", [], "clarification_required")
    try:
        dates = sorted({date(*map(int, parts)).isoformat() for parts in DATE_PATTERN.findall(question)})
        notice_month = MONTH_PATTERN.search(question) if not dates and RECALL_PATTERN.search(question) else None
        month_prefix = None
        if notice_month:
            year, month = map(int, notice_month.groups())
            month_prefix = date(year, month, 1).isoformat()[:7]
            dates = [date(year, month, monthrange(year, month)[1]).isoformat()]
        if len(dates) > 2:
            return _reply(current, "请指定一个截止日期，或两个要比较的截止日期。", [], "clarification_required")
        selection = initial_context(
            seed,
            model=model if model is not None else (models[0] if models else current["model"]),
            as_of=as_of if as_of is not None else (dates[-1] if dates else current["as_of"]),
        )
    except ValueError:
        if model is not None or as_of is not None:
            raise
        return _reply(current, "请提供有效的型号和日期，日期可用 YYYY-MM-DD。", [], "clarification_required")

    previous_as_of = current["as_of"]
    prior_citation_ids = current["last_citation_ids"]
    model_changed = selection["model"] != current["model"]
    current["model"] = selection["model"]
    current["as_of"] = selection["as_of"]
    if model_changed:
        current["previous_as_of"] = None
    elif current["as_of"] != previous_as_of:
        current["previous_as_of"] = previous_as_of
    model = current["model"]
    as_of = current["as_of"]
    scope = f"{model}（截至 {as_of}）"

    if APPROVAL_PATTERN.search(question):
        return _reply(
            current,
            f"{scope} 的演示问答只读取 CPSC 离线证据。正式风险审批、对外发布和预警由业务流程处理。",
            [],
            "out_of_scope",
        )
    if OUTSIDE_EVIDENCE_PATTERN.search(question):
        return _reply(
            current,
            f"{scope} 的离线资料无法支持这个问题。样本仅含美国 CPSC 公开事件关键词投影和召回公告。",
            [],
            "no_evidence",
        )

    documents = seed["documents"]
    selected = select_evidence(documents, model, as_of)
    recalls, reports = split_evidence(selected)
    if len(dates) == 2 or COMPARE_PATTERN.search(question):
        earlier = dates[0] if len(dates) == 2 else current.get("previous_as_of")
        if earlier is None and "公告前后" in question and recalls:
            earlier = (date.fromisoformat(recalls[-1]["published_at"]) - timedelta(days=1)).isoformat()
        if earlier and earlier < as_of:
            return _compare(current, documents, model, earlier, as_of)
        return _reply(current, "请指定一个早于当前截止日期的日期，或明确给出两个截止日期。", [], "clarification_required")

    explicit = [
        document
        for document in documents
        if re.search(rf"(?<![A-Z0-9]){re.escape(document['source_record_id'])}(?![A-Z0-9])", question.upper())
    ]
    if explicit or month_prefix or OTHER_MODEL_PATTERN.search(question):
        brand_names = {document["brand"] for document in documents if model in document["models"]}
        candidates = explicit or [
            document
            for document in documents
            if document["source_type"] == "official_recall"
            and (month_prefix or model not in document["models"])
        ]
        visible = [
            document
            for document in candidates
            if document["published_at"] <= as_of
            and (not month_prefix or document["published_at"].startswith(month_prefix))
            and (
                model in document["models"]
                or (document["source_type"] == "official_recall" and document["brand"] in brand_names)
            )
        ]
        return _answer_selected(current, visible, question, detail_level)

    if REFERENCE_PATTERN.search(question) and not model_changed:
        references = {
            document["source_record_id"]: document
            for document in documents
            if document["published_at"] <= as_of
        }
        previous = [references[record_id] for record_id in prior_citation_ids if record_id in references]
        ordinal = _reference_ordinal(question)
        if ordinal is not None:
            if ordinal >= len(prior_citation_ids) or prior_citation_ids[ordinal] not in references:
                return _reply(current, f"{scope} 下找不到刚才指定的引用。", [], "no_evidence")
            previous = [references[prior_citation_ids[ordinal]]]
        elif RECALL_PATTERN.search(question):
            previous = split_evidence(previous)[0]
        elif INCIDENT_PATTERN.search(question):
            previous = split_evidence(previous)[1]
        if previous:
            return _answer_selected(current, previous, question, detail_level)
        if not (RECALL_PATTERN.search(question) or INCIDENT_PATTERN.search(question) or IMAGE_PATTERN.search(question)):
            return _reply(current, "请指出要追问的公告、公开报告或引用编号。", [], "clarification_required")

    if IMAGE_PATTERN.search(question):
        return _answer_selected(current, recalls, question, detail_level)
    if RECALL_PATTERN.search(question):
        return _answer_selected(current, recalls, question, detail_level)
    if INCIDENT_PATTERN.search(question):
        return _answer_selected(current, reports, question, detail_level)
    if dates or models or model_changed or as_of != previous_as_of or OVERVIEW_PATTERN.search(question):
        return _answer_selected(current, selected, question, detail_level)
    return _reply(current, "请指定要查询的证据、召回公告或时间范围。", [], "clarification_required")


def _reference_ordinal(question: str) -> int | None:
    match = re.search(r"第\s*([一二三123])\s*条", question)
    if match:
        return {"一": 0, "二": 1, "三": 2, "1": 0, "2": 1, "3": 2}[match[1]]
    return None


def _compare(
    current: dict[str, Any], documents: list[Evidence], model: str, earlier: str, later: str
) -> dict[str, Any]:
    before = select_evidence(documents, model, earlier)
    after = select_evidence(documents, model, later)
    before_recalls, before_reports = split_evidence(before)
    after_recalls, after_reports = split_evidence(after)
    answer = (
        f"{model} 在同一离线样本中，截至 {earlier} 有 {len(before_reports)} 条公开报告、"
        f"{len(before_recalls)} 份匹配公告。到 {later} 有 {len(after_reports)} 条公开报告、"
        f"{len(after_recalls)} 份匹配公告。"
    )
    later_recalls = [document for document in after_recalls if document["published_at"] > earlier]
    if later_recalls:
        added = "、".join(f"{item['source_record_id']}（{item['published_at']}）" for item in later_recalls)
        answer += f"两个截止日期之间新增 CPSC 召回公告 {added}。"
    if after_reports:
        answer += "公开报告只保留提交叙述的关键词，事件结果仍需核验。"
    return _reply(current, answer, after, "answered" if after else "no_evidence")


def _answer_selected(
    current: dict[str, Any], documents: list[Evidence], question: str, detail_level: str
) -> dict[str, Any]:
    model = current["model"]
    scope = f"{model}（截至 {current['as_of']}）"
    if IMAGE_PATTERN.search(question):
        documents = [document for document in documents if document.get("assets")]
        if not documents:
            return _reply(current, f"{scope} 的选定证据在离线样本中没有图片附件。", [], "no_evidence")
        descriptions = "、".join(
            asset["caption"] for document in documents for asset in document["assets"] if asset.get("caption")
        )
        answer = f"{scope} 关联的证据提供图片链接和来源图注 {descriptions}。本轮依据来源元数据，图像内容待核验。"
        if any(model not in document["models"] for document in documents):
            answer += "其中其他型号的配图只作为反例，当前型号适用性要看匹配公告。"
        return _reply(current, answer, documents, "answered")
    if not documents:
        return _reply(current, f"{scope} 的离线样本中没有符合该问题的证据。", [], "no_evidence")

    recalls, reports = split_evidence(documents)
    lines = [f"{scope} 的离线证据"]
    for document in recalls:
        description = f"CPSC 召回公告 {document['source_record_id']} 发布于 {document['published_at']}。"
        if model not in document["models"]:
            models = "、".join(document["models"])
            description += f"样本索引覆盖的型号包括 {models}，与 {model} 不匹配，仅作同品牌错型号反例。"
        elif "qualifying serial numbers" in document["text"].lower():
            description += "适用范围为美国销售且序列号符合条件的 A1263 产品，需对照公告核验具体序列号。"
        else:
            description += f"公告的样本型号索引包含 {model}。"
        lines.append(description)
    if reports:
        lines.append(f"当前范围内有 {len(reports)} 条公开事件报告。样本仅保留提交叙述的关键词，事件结果仍需核验。")
        if detail_level != "brief":
            for document in reports:
                keywords = "、".join(document.get("matched_terms", [])) or "无命中关键词"
                lines.append(f"{document['source_record_id']}（{document['published_at']}）记录 {keywords}。")
    if detail_level == "detailed":
        lines.append("引用卡片保留原始记录编号、来源链接和发表日期。")
    return _reply(current, "\n".join(lines), documents, "answered")


def _reply(
    current: dict[str, Any], answer: str, documents: list[Evidence], status: str
) -> dict[str, Any]:
    citations = [citation(document, current["model"]) for document in documents]
    current["last_citation_ids"] = [item["evidence_id"] for item in citations]
    current["turn_count"] += 1
    summary = f"已处理 {current['turn_count']} 轮。当前范围为 {current['model']}，截至 {current['as_of']}。"
    if citations:
        summary += f"本轮涉及 {len(citations)} 条证据。"
    return {
        "answer": answer,
        "citations": citations,
        "state": current,
        "context_summary": summary,
        "status": status,
    }
