from app.report_chat.report_context import answer_from_report, search_report_evidence


STATE = {"model": "pilot", "turn_count": 0, "last_citation_ids": []}


def pdf_snapshot():
    record = {
        "evidence_id": "pdf-id",
        "source_record_id": "source-432",
        "source_type": "authorized_document",
        "source_url": "https://example.test/report.pdf",
        "published_at": "2025-05-01",
        "brand": "Workbench",
        "models": ["AX-411", "AX-412"],
        "text_kind": "pdf_extracted",
        "text": "Report abstract.",
        "artifact_id": "artifact",
        "artifact_version_id": "frozen-version",
        "passages": [
            {
                "passage_id": "population", "page": 15, "bbox": [.1, .2, .7, .4],
                "heading": None, "extraction": "pdf_text",
                "text": "The product’s intended or targeted use population includes infants and children.",
            },
            {
                "passage_id": "photographs", "page": 16, "bbox": [.2, .3, .8, .7],
                "heading": "Product photographs", "extraction": "pdf_text",
                "text": "Product photographs must be readily transferable to a Web site.",
            },
            {
                "passage_id": "repair", "page": 20, "bbox": [.1, .2, .7, .4], "kind": "table_row",
                "heading": None, "extraction": "pdf_text", "text": "Model: AX-411 | 维修: 免费换新",
            },
            {
                "passage_id": "refund", "page": 21, "bbox": [.1, .2, .7, .4], "kind": "table_row",
                "heading": None, "extraction": "pdf_text", "text": "Model: AX-412 | 退款: 退回原价",
            },
        ],
    }
    return {
        "report": {
            "subject": "pilot", "version": 1, "window_end": "2025-06-30",
            "snapshot_id": "known-snapshot",
        },
        "documents": [record],
    }


def answer(question, state=STATE):
    return answer_from_report(question, pdf_snapshot(), state, detail_level="standard")


def test_two_clauses_can_cite_different_passages_of_same_pdf_and_follow_second():
    question = "Which pages mention the product's intended or targeted use population and photographs readily transferable to a Web site?"
    result = answer(question)
    assert result["status"] == "answered"
    assert [(item["evidence_id"], item["locator"]["passage_id"]) for item in result["citations"]] == [
        ("pdf-id", "population"), ("pdf-id", "photographs"),
    ]
    semantic_followup = answer("展开第二条", result["state"])
    assert semantic_followup["status"] == "answered"
    citation, = semantic_followup["citations"]
    assert citation["locator"] == result["citations"][1]["locator"]
    assert "readily transferable" in semantic_followup["answer"]
    assert search_report_evidence(question, pdf_snapshot()["documents"], model="pilot") == result["citations"]
    assert len(search_report_evidence(question, pdf_snapshot()["documents"], model="pilot", limit=1)) == 1


def test_unknown_clause_is_partial_with_an_explicit_gap_and_no_fabricated_citation():
    result = answer("Which pages mention the intended or targeted use population and the shutoff temperature for LEU-5572?")
    assert result["status"] == "partial"
    assert [item["locator"]["page"] for item in result["citations"]] == [15]
    assert "本轮未找到足够证据的部分\n- the shutoff temperature for LEU-5572" in result["answer"]
    assert answer("查看当前报告 source-432 的稀有型光学调制器")["status"] == "no_evidence"


def test_legacy_passage_references_and_duplicate_clause_hits():
    legacy = {**STATE, "last_citation_ids": ["pdf-id"], "last_passage_ids": {"pdf-id": "photographs"}}
    result = answer("展开第一条", legacy)
    assert result["status"] == "answered"
    assert result["citations"][0]["locator"]["page"] == 16
    assert answer("展开第二条", legacy)["status"] == "no_evidence"
    assert answer("看第一条的 LEU-5572 关机温度", legacy)["status"] == "no_evidence"

    result = answer("intended use population; targeted use population")
    assert result["status"] == "answered"
    assert len(result["citations"]) == 1 and result["citations"][0]["locator"]["page"] == 15


def test_shared_model_does_not_borrow_other_table_rows():
    result = answer("AX-411 的维修和退款")
    assert result["status"] == "partial"
    assert [item["locator"]["page"] for item in result["citations"]] == [20]
    assert "退款" in result["answer"]
