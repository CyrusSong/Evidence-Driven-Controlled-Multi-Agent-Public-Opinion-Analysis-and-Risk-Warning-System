"""Approved, read-only report routines with versioned Skill instructions."""

import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import yaml

from ..workbench.domain import is_verified_notice

SKILLS_DIR = Path(__file__).resolve().parents[3] / "skills"
DATE_PATTERN = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
MODEL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:A[0-9]{4}|[A-Z]{1,5}[0-9][A-Z0-9]{3,}(?:/[A-Z0-9]{1,5})?)(?![A-Za-z0-9/])",
    re.IGNORECASE,
)
RECALL_ID_PATTERN = re.compile(r"(?<![\d-])\d{2}-?\d{3}(?![\d-])")


class Skill(NamedTuple):
    name: str
    description: str
    version: str


COMPARE = "compare-time-windows"
VERIFY = "verify-announcement-scope"
APPROVED_SKILLS = frozenset({COMPARE, VERIFY})


@lru_cache(maxsize=2)
def _load_skill(name: str) -> Skill:
    if name not in APPROVED_SKILLS:
        raise ValueError("Unknown workbench skill")
    raw = (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
    first, metadata, instructions = raw.split("---", maxsplit=2)
    if first.strip() or not instructions.strip():
        raise ValueError(f"Invalid skill: {name}")
    fields = yaml.safe_load(metadata)
    if fields["name"] != name:
        raise ValueError(f"Mismatched skill name: {name}")
    return Skill(name, fields["description"], fields["metadata"]["version"])


def run_skill(question: str, snapshot: dict) -> tuple[str, list[dict], str, Skill] | None:
    if any(word in question for word in ("比较", "对比", "变化")):
        raw_dates = DATE_PATTERN.findall(question)
        if len(raw_dates) == 2:
            return _compare_windows(snapshot, raw_dates)
    if "公告" in question and any(word in question for word in ("覆盖", "适用")):
        return _check_scope(snapshot, question)
    return None


def _compare_windows(snapshot: dict, raw_dates: list[str]):
    skill = _load_skill(COMPARE)
    try:
        start, end = sorted(date.fromisoformat(value).isoformat() for value in raw_dates)
    except ValueError:
        return "请给出有效的截止日期。", [], "clarification_required", skill
    if end > snapshot["retrieved_on"]:
        return "比较范围超出本版报告快照。请发起补查后选择报告新版本。", [], "out_of_scope", skill
    documents = snapshot["documents"]
    before = sum(document["published_at"] <= start for document in documents)
    after = [document for document in documents if document["published_at"] <= end]
    added = [document for document in after if document["published_at"] > start]
    return f"截至 {start} 有 {before} 条材料，截至 {end} 有 {len(after)} 条，新增 {len(added)} 条。", added, "answered", skill


def _check_scope(snapshot: dict, question: str):
    skill = _load_skill(VERIFY)
    models = set(match.upper() for match in MODEL_PATTERN.findall(question))
    if not models:
        models = set(match.upper() for match in MODEL_PATTERN.findall(snapshot["subject"]))
    if len(models) != 1:
        return "请提供一个要核对的完整型号。", [], "clarification_required", skill
    target = next(iter(models))
    notices = [doc for doc in snapshot["documents"] if is_verified_notice(doc)]
    identifiers = {identifier.replace("-", "") for identifier in RECALL_ID_PATTERN.findall(question)}
    scoped = (
        [doc for doc in notices if doc["source_record_id"].replace("-", "") in identifiers]
        if identifiers else notices
    )
    if not scoped:
        return "本版快照没有可用于核对适用范围的已核验召回公告。", [], "no_evidence", skill
    match = any(target in {entry.upper() for entry in doc["models"]} for doc in scoped)
    body = (
        f"公告提供的结构化型号包括 {target}。是否适用于某台设备仍需要核对公告的市场与批次。"
        if match else f"本版公告的结构化型号里未找到 {target}。"
    )
    return body, scoped, "answered", skill
