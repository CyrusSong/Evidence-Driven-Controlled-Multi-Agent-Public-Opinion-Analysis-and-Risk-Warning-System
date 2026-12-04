from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, StringConstraints, ValidationError, field_validator, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
SourceType = Literal["official_recall", "public_incident_report", "authorized_document", "media_report"]
MAX_IMPORT_ROWS = 1000
MAX_SNAPSHOT_ROWS = 200
BATTERY_SAFETY_TERMS = {
    "battery safety", "fire", "overheating", "smoke", "过热", "起火", "冒烟", "电池安全", "充电宝安全",
}


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def theme_key(value: str) -> str:
    value = normalize(value)
    return "battery safety" if value in BATTERY_SAFETY_TERMS else value


def _web_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https") or not parts.hostname
        or parts.username is not None or any(char.isspace() for char in value)
    ):
        raise ValueError("来源链接必须使用 HTTP 或 HTTPS")
    return value


class EvidenceAsset(BaseModel):
    type: Literal["image"] = "image"
    url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2048)]
    caption: Annotated[str, StringConstraints(max_length=400)] = ""

    check_url = field_validator("url")(_web_url)


class VideoSegment(BaseModel):
    start_ms: int = Field(ge=0, le=600_000)
    end_ms: int = Field(gt=0, le=600_000)
    kind: Literal["asr", "ocr", "subtitle"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

    @model_validator(mode="after")
    def validate_interval(self):
        if self.start_ms >= self.end_ms:
            raise ValueError("视频片段结束时间必须晚于开始时间")
        return self


class SearchCard(BaseModel):
    card_type: Literal["weather", "calendar", "stock"]
    provider: Name
    observed_at: datetime
    source_date: date | None = None
    fields: dict[Name, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]] = Field(
        min_length=1, max_length=20,
    )

    @field_validator("observed_at")
    @classmethod
    def validate_observed_at(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("搜索卡片的观察时间必须包含时区")
        return value.astimezone(UTC)


class DocumentInput(BaseModel):
    source_type: SourceType
    source_record_id: Name
    source_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    published_at: date
    brand: Name
    models: list[Name] = Field(default_factory=list, max_length=80)
    theme: Name | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50_000)]
    text_kind: Name = "original"
    matched_terms: list[Name] = Field(default_factory=list, max_length=40)
    hazards: list[Name] = Field(default_factory=list, max_length=40)
    assets: list[EvidenceAsset] = Field(default_factory=list, max_length=30)
    video_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    video_duration_ms: Annotated[int, Field(gt=0, le=600_000)] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    video_segments: list[VideoSegment] = Field(default_factory=list, max_length=120, exclude_if=lambda value: not value)
    search_card: SearchCard | None = Field(default=None, exclude_if=lambda value: value is None)

    check_url = field_validator("source_url")(_web_url)

    @model_validator(mode="after")
    def validate_media(self):
        video = self.video_sha256 is not None or self.video_duration_ms is not None or bool(self.video_segments)
        if video or self.text_kind == "video_extract":
            if (
                self.source_type != "media_report" or self.text_kind != "video_extract" or self.search_card is not None
                or self.video_sha256 is None or self.video_duration_ms is None or not self.video_segments
                or any(segment.end_ms > self.video_duration_ms for segment in self.video_segments)
            ):
                raise ValueError("视频材料需要来源摘要、文件哈希、时长及有效的识别片段")
        if self.search_card is not None or self.text_kind == "search_card":
            if self.source_type != "media_report" or self.text_kind != "search_card" or self.search_card is None:
                raise ValueError("搜索卡片必须作为媒体背景材料导入")
            observed = self.search_card.observed_at.date()
            if self.published_at < max(observed, self.search_card.source_date or observed):
                raise ValueError("搜索卡片可用日期早于来源日期或观察日期")
        return self


class EvidencePassage(BaseModel):
    passage_id: Name
    page: int = Field(ge=1)
    bbox: list[Annotated[float, Field(ge=0, le=1)]] = Field(min_length=4, max_length=4)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6000)]
    kind: Literal["text", "table_row"]
    heading: Name | None = None
    ordinal: int = Field(ge=0)
    extraction: Literal["pdf_text", "ocr"] = "pdf_text"
    confidence: float | None = Field(default=None, ge=0, le=1)


class SourceProvenance(BaseModel):
    source_key: Name
    revision: int = Field(ge=1)
    approval_ref: Name
    approved_by: Name
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    trust: Literal["reported", "official_notice"]


class Document(DocumentInput):
    evidence_id: str
    origin: Literal["fixture", "import", "sync"]
    provenance: SourceProvenance | None = None
    artifact_id: str | None = None
    artifact_version_id: str | None = None
    passages: list[EvidencePassage] = Field(default_factory=list, max_length=750)


class PublicationWindow(BaseModel):
    window_start: date
    window_end: date


class EventInput(PublicationWindow):
    subject: Name
    theme: Name


class MonitoringInput(PublicationWindow):
    subject: Name | None = None
    theme: Name | None = None


class Finding(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
    evidence_ids: list[str] = Field(min_length=1, max_length=30)
    status: Literal["official_notice", "source_statement", "unverified", "analysis"] = "analysis"


class CoreArtifacts(BaseModel):
    task_id: str
    generation_id: str
    host_discussion_count: int
    markdown: str
    evidence_scope: Literal["unverified_supplement"] = "unverified_supplement"


class AnalysisResult(BaseModel):
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    findings: list[Finding] = Field(max_length=MAX_SNAPSHOT_ROWS)
    verdict: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    mode: Name
    core_artifacts: CoreArtifacts | None = None


@dataclass(frozen=True, slots=True)
class AnalysisInput:
    event: dict
    evidence: tuple[Document, ...]
    snapshot_id: str


AnalysisRunner = Callable[[AnalysisInput], AnalysisResult]


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: object) -> str:
    return sha256(json_text(value).encode("utf-8")).hexdigest()


def parse_import(format_name: str, content: str) -> list[DocumentInput]:
    if format_name == "json":
        value = json.loads(content.lstrip("\ufeff"))
        rows = value.get("documents") if isinstance(value, dict) else value
    else:
        rows = []
        for row in csv.DictReader(io.StringIO(content.lstrip("\ufeff")), strict=True):
            if None in row or any(value is None for value in row.values()):
                raise ValueError("CSV 列数不一致")
            fields = {"models", "matched_terms", "hazards", "assets"}
            entry = {key: value for key, value in row.items() if value or key in fields}
            for field in fields & entry.keys():
                value = entry[field].strip()
                if value.startswith("["):
                    entry[field] = json.loads(value)
                else:
                    entry[field] = value.split("|") if value else []
            rows.append(entry)
    if not isinstance(rows, list) or not rows or len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"每次应提供 1–{MAX_IMPORT_ROWS} 条资料")
    return [DocumentInput.model_validate(row) for row in rows]


def fixture_documents(content: str) -> list[DocumentInput]:
    documents = parse_import("json", content)
    for doc in documents:
        if doc.theme is None:
            doc.theme = "battery safety"
        if doc.source_type == "official_recall":
            # The fixture's structured fields can omit a model named in its announcement.
            doc.models = list(dict.fromkeys([*doc.models, *re.findall(r"\bA\d{4}\b", doc.text)]))
    return documents


def content_key(doc: DocumentInput, *, origin: str) -> str:
    projected = origin == "fixture" and doc.text_kind == "keyword_projection_unverified"
    return fingerprint({
        "brand": normalize(doc.brand), "models": sorted({normalize(model) for model in doc.models}),
        "kind": doc.source_type, "text": doc.video_sha256 or normalize(doc.text),
        "projection_id": doc.source_record_id if projected else None,
    })


def matches(doc: Document, subject: str, theme: str) -> bool:
    brand = normalize(doc.brand)
    models = {normalize(model) for model in doc.models}
    subjects = {brand} | models | {f"{brand} {model}" for model in models}
    if subject not in subjects:
        return False
    return theme in document_themes(doc)


def document_themes(doc: Document) -> set[str]:
    if doc.theme:
        return {theme_key(doc.theme)}
    return {theme_key(term) for term in doc.matched_terms}


def is_verified_notice(document: Document | Mapping[str, object]) -> bool:
    """Resolve trust from a validated document or its frozen server-side record."""
    if isinstance(document, Document):
        source_type, origin, provenance = document.source_type, document.origin, document.provenance
    else:
        source_type, origin, provenance = document.get("source_type"), document.get("origin"), document.get("provenance")
    if source_type != "official_recall" or origin not in ("fixture", "sync"):
        return False
    if origin == "fixture":
        return True
    if provenance is None:
        return False
    try:
        return SourceProvenance.model_validate(provenance).trust == "official_notice"
    except ValidationError:
        return False


def risk_for(evidence: tuple[Document, ...]) -> dict:
    official_count = sum(is_verified_notice(item) for item in evidence)
    signal_count = sum(item.source_type == "public_incident_report" for item in evidence)
    reasons = [f"{len(evidence)} 条去重证据，{signal_count} 条公开事故报告线索。"]
    if official_count:
        level = "high"
        reasons.append(f"来源快照中存在 {official_count} 份已收录的官方召回公告，适用条件以公告为准。")
    elif signal_count >= 2:
        level = "medium"
        reasons.append("多条公开报告达到线索复核的门槛。")
    elif evidence:
        level = "low"
        reasons.append("当前公开报告线索数未达到升级门槛，建议审核证据范围。")
    else:
        level = "unrated"
        reasons.append("当前主题及时间窗未取得匹配证据。")
    return {
        "level": level, "reasons": reasons, "rule_version": "workbench-risk-v1",
        "evidence_count": len(evidence), "official_notice_count": official_count,
        "public_incident_count": signal_count,
    }


def offline_analysis(inputs: AnalysisInput) -> AnalysisResult:
    # Fixed offline stages mirror the local and public viewpoints plus comparison.
    insight = [doc for doc in inputs.evidence if doc.source_type != "official_recall"]
    media = [doc for doc in inputs.evidence if doc.source_type == "official_recall"]
    findings = []
    for doc in [*insight, *media]:
        if is_verified_notice(doc):
            status, label = "official_notice", "官方召回公告"
        elif doc.source_type == "official_recall":
            status, label = "source_statement", "召回相关材料，来源待核验"
        elif doc.text_kind == "keyword_projection_unverified":
            status, label = "unverified", "公开报告关键词投影"
        else:
            status, label = "source_statement", "导入来源陈述"
        findings.append(Finding(
            text=f"{label}（{doc.published_at.isoformat()}）{doc.text[:480]}",
            evidence_ids=[doc.evidence_id],
            status=status,
        ))
    risk = risk_for(inputs.evidence)
    verdict = (
        "已有收录的同范围召回公告，具体设备适用性须按公告条件核对。"
        if risk["official_notice_count"]
        else "当前证据快照未收录同范围的官方召回公告。"
    )
    return AnalysisResult(
        summary=f"该专题的证据快照包含 {len(insight)} 条反馈或材料与 {len(media)} 条召回来源。{verdict}",
        findings=findings, verdict=verdict, mode="offline_fixture",
    )
