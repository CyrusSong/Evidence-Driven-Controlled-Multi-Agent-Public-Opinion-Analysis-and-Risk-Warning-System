from datetime import date
from pathlib import Path

import pytest

from app.report_chat.report_comparison import compare_reports
from app.workbench.domain import EventInput
from app.workbench.service import WorkbenchService


def _evidence(record_id, evidence_id, *, source_type="authorized_document", **fields):
    return {
        "evidence_id": evidence_id,
        "source_record_id": record_id,
        "source_type": source_type,
        "source_url": "https://example.org/records",
        "published_at": "2025-01-01",
        "brand": "Anker",
        "models": ["A1263"],
        "text": f"资料 {record_id}",
        "text_kind": "original",
        "origin": "import",
        **fields,
    }


def _report(version, evidence, **risk):
    return {
        "event_id": "event-a",
        "report_id": f"report-{version}",
        "version": version,
        "subject": "Anker A1263",
        "evidence": evidence,
        "risk": {"level": "low", "rule_version": "workbench-risk-v1", **risk},
    }


def test_compare_prioritizes_verified_addition_and_preserves_both_pdf_versions():
    def pdf(version):
        return _evidence(
            "manual", "manual-id", artifact_id="pdf", artifact_version_id=f"pdf-{version}",
            passages=[{
                "passage_id": f"passage-{version}", "page": version, "bbox": [0, 0, 1, 1],
                "heading": None, "text": f"说明书第 {version} 版",
            }],
        )

    new_notice = _evidence("recall", "official", source_type="official_recall", origin="fixture")
    removed = _evidence("incident", "before", source_type="public_incident_report")
    other_addition = _evidence("new-notes", "other")
    first = _report(1, [pdf(1), removed], official_notice_count=0, reasons=["没有已核验公告。"])
    second = _report(2, [other_addition, pdf(2), new_notice], level="high", official_notice_count=1)

    result = compare_reports(second, first)

    assert result["status"] == "answered"
    assert "低风险 → 高风险" in result["answer"]
    assert "已核验官方公告 · 0 → 1 条" in result["answer"]
    assert "新增 2 条、移除 1 条、修订 1 条" in result["answer"]
    assert "第 1 版评分依据 · 没有已核验公告。" in result["answer"]
    assert "列出部分变化" in result["answer"]
    assert [(item["evidence_id"], item["report_version"]) for item in result["citations"]] == [
        ("official", 2), ("before", 1), ("manual-id", 1), ("manual-id", 2),
    ]
    assert [item["locator"]["version_id"] for item in result["citations"][2:]] == ["pdf-1", "pdf-2"]
    assert result == compare_reports(first, second)


def test_compare_revision_uses_source_identity_and_discloses_rule_uncertainty():
    older = _report(1, [_evidence("record", "old")], rule_version=None)
    newer = _report(2, [_evidence("record", "new")], level="high")

    result = compare_reports(older, newer)

    assert "新增 0 条、移除 0 条、修订 1 条" in result["answer"]
    assert "缺少规则版本" in result["answer"]
    assert result["status"] == "partial"
    assert [item["report_id"] for item in result["citations"]] == ["report-1", "report-2"]

    older["risk"]["rule_version"] = "earlier-rule"
    assert "无法单独确定规则与证据各自的影响" in compare_reports(older, newer)["answer"]


def test_compare_rejects_different_events_and_reports_no_evidence_changes():
    evidence = [_evidence("record", "same")]
    first = _report(1, evidence)
    second = _report(2, evidence)
    result = compare_reports(first, second)
    assert "新增 0 条、移除 0 条、修订 0 条" in result["answer"]
    assert result["citations"] == []

    with pytest.raises(ValueError):
        compare_reports(first, first)
    with pytest.raises(ValueError):
        compare_reports(first, {**second, "event_id": "event-b"})


def test_report_lookup_by_version_is_scoped_to_workspace_and_event(tmp_path):
    fixture = Path(__file__).resolve().parents[1] / "data" / "cpsc_powerbank_seed.json"
    service = WorkbenchService(db_path=tmp_path / "state.sqlite3", fixture_path=fixture)
    event = service.create_event("team", "analyst", EventInput(
        subject="Anker A1263", theme="电池安全", window_start=date(2024, 1, 1), window_end=date(2025, 6, 13),
    ))
    job = service.enqueue_job("team", "analyst", event["event_id"], "v1")
    assert service.run_job("team", job["job_id"])

    report = service.get_report_version("team", event["event_id"], 1)
    assert service.get_report("team", report["report_id"]) == report
    assert report["version"] == 1
    with pytest.raises(LookupError):
        service.get_report_version("another-team", event["event_id"], 1)
    with pytest.raises(LookupError):
        service.get_report_version("team", "another-event", 1)
    with pytest.raises(LookupError):
        service.get_report_version("team", event["event_id"], 2)
