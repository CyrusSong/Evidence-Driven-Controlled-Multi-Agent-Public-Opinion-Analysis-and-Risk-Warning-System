from app.report_chat.report_context import answer_from_report, search_report_evidence


def _record(source_id, source_type, *, origin="import"):
    return {
        "evidence_id": f"evidence-{source_id}",
        "source_record_id": source_id,
        "source_type": source_type,
        "source_url": f"https://example.test/evidence/{source_id}",
        "published_at": "2025-04-02",
        "brand": "Example",
        "models": ["A1263"],
        "text_kind": "imported",
        "text": "样例材料。",
        "origin": origin,
    }


def _explain(risk, documents):
    return answer_from_report(
        "解释本版风险结论和证据依据",
        {"report": {
            "subject": "A1263", "version": 1, "snapshot_id": "snapshot", "window_end": "2025-04-03",
            "risk": risk,
        }, "documents": documents},
        {"model": "A1263", "turn_count": 0},
        detail_level="standard",
    )


def test_report_explanation_never_labels_imported_recall_as_verified():
    incidents = [_record("submitted-a", "public_incident_report"), _record("submitted-b", "public_incident_report")]
    claimed = {**_record("claimed-recall", "official_recall"), "official_notice_verified": True}
    result = _explain({
        "level": "medium", "rule_version": "workbench-risk-v1", "public_incident_count": 2,
        "official_notice_count": 0, "reasons": ["多条公开报告达到线索复核的门槛。"],
    }, [claimed, *incidents])
    assert result["status"] == "answered"
    assert "[1] 达到复核门槛的公开事故报告 · submitted-a" in result["answer"]
    assert "[3] 快照中的其他材料 · claimed-recall" in result["answer"]
    assert result["citations"][2]["official_notice_verified"] is False
    assert "待核验" in result["citations"][2]["source_warning"]

    search = search_report_evidence("有哪些公开事故报告？", [claimed, *incidents], model="A1263")
    assert [citation["evidence_id"] for citation in search] == [record["evidence_id"] for record in incidents]


def test_explanation_signals_when_frozen_rule_basis_cannot_be_recovered():
    claimed = _record("claimed-recall", "official_recall")
    result = _explain({
        "level": "high", "rule_version": "workbench-risk-v1", "official_notice_count": 1,
        "reasons": ["原报告留存的评分依据。"],
    }, [claimed])
    assert result["status"] == "partial"
    assert "原报告留存的评分依据" in result["answer"]
    assert "请复核证据快照" in result["answer"]
    assert result["citations"][0]["official_notice_verified"] is False

    unrated = _explain({"level": "unrated", "reasons": ["当前窗口无证据。"]}, [])
    assert unrated["status"] == "no_evidence" and not unrated["citations"]
