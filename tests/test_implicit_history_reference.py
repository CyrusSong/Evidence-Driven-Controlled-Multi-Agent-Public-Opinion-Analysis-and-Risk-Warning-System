import pytest

from app.report_chat.history_reference import (
    answer_history_reference,
    answer_implicit_history_reference,
    parse_implicit_reference,
)


@pytest.mark.parametrize(("question", "expected"), [
    ("最早提到的那份公告", ("verified_notice", True)),
    ("最早提到的事故报告", ("public_incident_report", True)),
    ("请回看最近引用过的那条公开事故报告。", ("public_incident_report", False)),
    ("最近提到的公告是什么？", ("verified_notice", False)),
    ("过去最新公告", None),
    ("最早提到的那份公告是否适用？", None),
    ("第 1 轮的第 1 条证据", None),
])
def test_recognizes_only_chronological_citation_requests(question, expected):
    assert parse_implicit_reference(question) == expected


def test_recall_revalidates_the_frozen_report_and_preserves_the_original_locator():
    locator = {"artifact_id": "pdf", "version_id": "pdf-v1", "passage_id": "p1"}
    notice = {
        "evidence_id": "notice-1", "source_type": "official_recall", "origin": "fixture",
        "artifact_id": "pdf", "artifact_version_id": "pdf-v1", "passages": [{"passage_id": "p1"}],
    }
    report = {
        "report_id": "r1", "event_id": "evt", "subject": "报告", "version": 1,
        "window_end": "2025-01-31", "snapshot_id": "snapshot1", "evidence": [notice],
    }
    state = {"turn_count": 40}
    citation = {
        "evidence_id": "notice-1", "source_record_id": "001", "source_type": "official_recall",
        "official_notice_verified": True, "locator": locator, "excerpt": "原始公告片段",
    }

    def load_other_report(report_id):
        return {**report, "report_id": report_id, "version": 2}

    reply = answer_implicit_history_reference(report, state, "verified_notice", True, 3, [(1, citation)], load_other_report)
    assert reply["status"] == "answered"
    assert "第 3 轮的第 2 条证据" in reply["answer"]
    assert reply["citations"][0]["locator"] == locator
    assert reply["state"]["turn_count"] == 41

    cross_version = {**citation, "report_id": "r2", "report_version": 2}
    denied = answer_implicit_history_reference(
        report, state, "verified_notice", True, 3, [(1, cross_version)], load_other_report,
    )
    assert denied["status"] == "no_evidence" and denied["citations"] == []
    explicit = answer_history_reference(report, state, 3, 1, cross_version, load_other_report)
    assert explicit["citations"][0]["report_version"] == 2

    unverified = {**report, "evidence": [{**notice, "origin": "manual"}]}
    denied = answer_implicit_history_reference(
        unverified, state, "verified_notice", True, 3, [(1, citation)], load_other_report,
    )
    assert denied["status"] == "no_evidence" and denied["citations"] == []


def test_ambiguous_turn_preserves_the_original_citation_indices():
    first = {"evidence_id": "incident-1", "source_record_id": "001", "source_type": "public_incident_report"}
    second = {"evidence_id": "incident-2", "source_record_id": "002", "source_type": "public_incident_report"}
    report = {
        "report_id": "r1", "event_id": "evt", "subject": "报告", "version": 1,
        "window_end": "2025-01-31", "snapshot_id": "snapshot1", "evidence": [first, second],
    }
    reply = answer_implicit_history_reference(
        report, {"turn_count": 40}, "public_incident_report", False, 35, [(0, first), (2, second)], lambda _: None,
    )
    assert reply["status"] == "clarification_required"
    assert "第 35 轮" in reply["answer"]
    assert "第 1 条（001）" in reply["answer"] and "第 3 条（002）" in reply["answer"]
    assert not reply["citations"]
