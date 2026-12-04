from app.report_chat.report_context import search_report_evidence


def rule_document(*, boundary_extraction="pdf_text"):
    data = [
        ("Comment 12. The proposed storage threshold for portable products is 930 units.", "pdf_text"),
        ("For the reasons discussed in the preamble, the Commission amends part 800.", boundary_extraction),
        ("The storage threshold for portable products shall be 740 units.", "pdf_text"),
        ("[FR Doc. 2020–12345 Filed 1–1–20]", "pdf_text"),
        ("For a separate topic, the storage threshold for portable products shall be 800 units.", "pdf_text"),
    ]
    passages = [
        {"passage_id": str(index), "page": index, "bbox": [0.1, 0.1, 0.5, 0.5], "heading": None,
         "text": text, "kind": "text", "extraction": extraction}
        for index, (text, extraction) in enumerate(data, 1)
    ]
    return {
        "evidence_id": "rule-evidence", "source_record_id": "rule-demo",
        "source_type": "authorized_document", "source_url": "https://example.test/rule",
        "text": "\n".join(text for text, _ in data), "text_kind": "pdf_extracted",
        "published_at": "2025-02-01", "brand": "pilot", "models": [],
        "artifact_id": "rule-artifact", "artifact_version_id": "rule-version",
        "origin": "import", "passages": passages,
    }


def locate(question, document):
    results = search_report_evidence(question, [document], model="pilot")
    return [(item["locator"]["page"], item["official_notice_verified"]) for item in results]


def test_regulatory_preference_only_with_explicit_intent_and_native_enactment_boundary():
    document = rule_document()
    assert locate("storage threshold", document) == [(1, False)]
    assert locate("storage threshold in the final rule text", document) == [(3, False)]
    assert locate("storage threshold in public comments", document) == [(1, False)]
    assert locate("storage threshold in the final rule text", rule_document(boundary_extraction="ocr")) == [(1, False)]
    assert locate("storage threshold in the official final rule text", document) == []


def test_regulatory_preference_does_not_treat_an_unrelated_rule_as_evidence():
    assert locate("BLE-4999 shutoff temperature in the final rule text", rule_document()) == []


def test_preamble_word_can_supply_lexical_evidence_when_no_reduced_query_matches():
    document = rule_document()
    document["passages"][0]["text"] = "The preamble includes read-only material from ASTM F1234-17."
    assert locate("In the preamble where is temporary read-only access to ASTM F1234-17 described?", document) == [(1, False)]
