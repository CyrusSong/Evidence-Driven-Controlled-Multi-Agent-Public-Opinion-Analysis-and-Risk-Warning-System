"""Evidence selection for the offline CPSC fixture."""

from collections.abc import Iterable
from typing import Any

from ..workbench.domain import is_verified_notice

Evidence = dict[str, Any]
UNVERIFIED_NOTICE_WARNING = "材料来源待核验，请通过正式公告核对召回情况。"


def select_evidence(
    documents: Iterable[Evidence], model: str, as_of: str
) -> list[Evidence]:
    """Return exact model matches published on or before the selected date."""
    selected = [
        document
        for document in documents
        if model in document["models"] and document["published_at"] <= as_of
    ]
    return sorted(selected, key=lambda document: document["published_at"])


def split_evidence(documents: Iterable[Evidence]) -> tuple[list[Evidence], list[Evidence]]:
    recalls = []
    reports = []
    for document in documents:
        if document["source_type"] == "official_recall":
            recalls.append(document)
        elif document["source_type"] == "public_incident_report":
            reports.append(document)
    return recalls, reports


def citation(document: Evidence, model: str) -> dict[str, Any]:
    record_id = document["source_record_id"]
    is_recall = document["source_type"] == "official_recall"
    title = document["text"].splitlines()[0] if is_recall else f"公开事件报告 {record_id}"
    result = {
        "evidence_id": record_id,
        "source_record_id": record_id,
        "source_type": document["source_type"],
        "text_kind": document["text_kind"],
        "title": title,
        "url": document["source_url"],
        "source_url": document["source_url"],
        "published_at": document["published_at"],
        "brand": document["brand"],
        "models": list(document["models"]),
        "excerpt": document["text"][:950],
        "applicability": "matched_model" if model in document["models"] else "different_model",
        "assets": [dict(asset) for asset in document.get("assets", [])],
    }
    if "origin" in document or "official_notice_verified" in document:
        verified = is_verified_notice(document)
        result["official_notice_verified"] = verified
        if is_recall and not verified:
            result["title"] = f"待核验的召回材料 {record_id}"
            result["source_warning"] = UNVERIFIED_NOTICE_WARNING
    return result
