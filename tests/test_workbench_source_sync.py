import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

from app.workbench.domain import EventInput, risk_for, Document
from app.workbench.service import WorkbenchService
from app.workbench.source_sync import FeedError, SourceConfig, SourceRegistry, create_source_router, load_source_config
from app.workbench_identity import Identity


def source_document(record="notice-001", text="Initial scope"):
    return {
        "source_type": "official_recall", "source_record_id": record,
        "source_url": "https://example.test/consumer-notices/001",
        "published_at": "2025-04-02", "brand": "SampleBrand",
        "models": ["K100"], "theme": "controls",
        "text": text, "text_kind": "official_notice",
    }


def line(revision, document):
    return (json.dumps({"document": document, "revision": revision}) + "\n").encode()


def setup(tmp_path, *, trust="official_notice"):
    config = SourceConfig(
        source_key="approved-test-export", workspace_id="team-a", path=tmp_path / "feed.jsonl",
        source_type="official_recall", approval_ref="pilot-RO-001", approved_by="source-owner",
        trust=trust, poll_seconds=2,
    )
    config.path.write_bytes(b"")
    db_path = tmp_path / "workbench.sqlite3"
    registry = SourceRegistry(db_path)
    workbench = WorkbenchService(db_path=db_path, fixture_path=tmp_path / "empty-fixture.json")
    registry.register(config)
    return config, db_path, registry, workbench


def generate_report(workbench, event, request_id):
    queued = workbench.enqueue_job("team-a", "analyst", event["event_id"], request_id)
    workbench.run_job("team-a", queued["job_id"])
    job = workbench.get_job("team-a", queued["job_id"])
    assert job["status"] == "completed"
    return workbench.get_report("team-a", job["report_id"])


def test_registry_provenance_and_frozen_version_replay(tmp_path):
    config, db_path, registry, workbench = setup(tmp_path)
    document = source_document()
    # Uploads containing the same URL, label and purported provenance remain user-supplied.
    spoofed = {**document, "origin": "sync", "provenance": {"trust": "official_notice"}}
    workbench.import_text("team-a", "analyst", "json", json.dumps([spoofed]))
    event = workbench.create_event("team-a", "analyst", EventInput(
        subject="SampleBrand K100", theme="controls", window_start=date(2025, 4, 1), window_end=date(2025, 4, 3),
    ))
    report_before = generate_report(workbench, event, "before")
    assert report_before["risk"]["official_notice_count"] == 0
    assert report_before["evidence"][0]["provenance"] is None

    initial = line(1, document)
    config.path.write_bytes(initial)
    applied = registry.sync_once(config, workbench)
    assert applied["revised"] == 1 and applied["cursor_offset"] == len(initial)
    first = generate_report(workbench, event, "first")
    assert first["risk"]["official_notice_count"] == 1
    item = first["evidence"][0]
    assert item["provenance"]["approval_ref"] == "pilot-RO-001"
    assert item["provenance"]["revision"] == 1

    # Replayed input consumes bytes without duplicating evidence, and a correction has a fresh evidence identifier.
    config.path.write_bytes(initial + initial + line(2, source_document(text="Corrected scope")))
    restarted = SourceRegistry(db_path)
    restarted.register(config)
    applied = restarted.sync_once(config, workbench)
    assert applied["duplicates"] == 1 and applied["revised"] == 1
    after = generate_report(workbench, event, "after")
    assert after["evidence"][0]["provenance"]["revision"] == 2
    assert after["evidence"][0]["evidence_id"] != item["evidence_id"]
    assert after["evidence"][0]["text"] == "Corrected scope"
    assert workbench.get_report("team-a", first["report_id"]) == first
    assert workbench.get_report("team-a", report_before["report_id"]) == report_before
    assert restarted.sync_once(config, workbench)["status"] == "idle"


def test_persistent_failure_retry_prefix_and_workspace_isolation(tmp_path):
    config, db_path, registry, workbench = setup(tmp_path, trust="reported")
    first = line(1, source_document())
    config.path.write_bytes(first + b'{"revision":')
    assert registry.sync_once(config, workbench)["cursor_offset"] == len(first)
    assert registry.sync_once(config, workbench)["status"] == "idle"
    prefix = first
    other = line(1, source_document(record="notice-002", text="Second record"))
    conflicting = line(1, source_document(text="Changed committed revision"))
    config.path.write_bytes(prefix + other + conflicting)
    failed = registry.sync_once(config, workbench, clock=lambda: 100)
    assert failed["status"] == "failed"
    assert registry.list_sources("team-a")[0]["cursor_offset"] == len(prefix)
    assert len(workbench.list_documents("team-a")) == 1
    assert SourceRegistry(db_path).sync_once(config, workbench, clock=lambda: 101)["status"] == "backoff"
    config.path.write_bytes(prefix + other)
    success = registry.sync_once(config, workbench, clock=lambda: 102)
    assert success["status"] == "completed" and success["inserted"] == 1
    docs = tuple(Document.model_validate(item) for item in workbench.list_documents("team-a"))
    assert len(docs) == 2 and all(item.provenance.trust == "reported" for item in docs)
    assert risk_for(docs)["official_notice_count"] == 0

    config.path.write_bytes(prefix.replace(b"Initial", b"Updated") + other)
    changed = registry.sync_once(config, workbench, clock=lambda: 103)
    assert "bytes changed" in changed["error"]
    assert registry.list_sources("team-a")[0]["cursor_offset"] == len(prefix + other)
    with pytest.raises(FeedError, match="recorded source authorization"):
        registry.register(config.model_copy(update={"trust": "official_notice"}))

    def identity(x_team: str = Header("team-a")):
        return Identity("analyst", x_team, "analyst")

    app = FastAPI()
    app.include_router(create_source_router(db_path=db_path, resolve_identity=identity))
    with TestClient(app) as client:
        base = "/api/workbench/sources"
        sources = client.get(base).json()["sources"]
        assert sources[0]["source_key"] == config.source_key and "path" not in sources[0]
        runs = client.get(f"{base}/{config.source_key}/runs").json()["runs"]
        assert [entry["status"] for entry in runs].count("failed") == 2
        assert client.get(base, headers={"X-Team": "team-b"}).json() == {"sources": []}
        assert client.get(f"{base}/{config.source_key}/runs", headers={"X-Team": "team-b"}).status_code == 404


def test_overlapping_sync_and_config_path_resolution(tmp_path):
    config, db_path, registry, workbench = setup(tmp_path)
    path = tmp_path / "approval.json"
    values = config.model_dump(mode="json")
    values["path"] = "feed.jsonl"
    path.write_text(json.dumps(values), encoding="utf-8")
    loaded = load_source_config(path)
    assert loaded.approval_digest == config.approval_digest
    config.path.write_bytes(line(1, source_document()))
    second_registry = SourceRegistry(db_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda source: source.sync_once(config, workbench), (registry, second_registry)))
    assert sum(item.get("inserted", 0) for item in results) == 1
    assert len(registry.list_runs(config.workspace_id, config.source_key)) == 1
