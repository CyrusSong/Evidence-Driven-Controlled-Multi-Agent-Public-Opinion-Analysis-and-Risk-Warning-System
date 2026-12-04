from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from app.workbench import pdf_parse
from app.workbench.pdf_artifacts import create_pdf_router
from app.workbench.pdf_parse import parse_pdf, render_pdf_page
from app.workbench.router import create_router
from app.workbench_identity import Identity

PREFIX = "/api/workbench"
PDFS = PREFIX + "/pdf-artifacts"
FIXTURE = Path(__file__).resolve().parents[1] / "data" / "cpsc_powerbank_seed.json"
ANALYST = {"Authorization": "Bearer test-analyst"}
REVIEWER = {"Authorization": "Bearer test-reviewer"}
OUTSIDE = {"Authorization": "Bearer test-peer"}
METADATA = {
    "source_url": "https://example.org/notice.pdf",
    "source_record_id": "evidence-notice-17",
    "published_at": "2025-04-01",
    "brand": "Example",
    "models": '["A007"]',
    "theme": "电池安全",
    "authorized": "true",
}


def sample_pdf(*page_contents, page_options=""):
    """Build a tiny PDF fixture with labeled text and vector lines."""
    streams = [content.encode("ascii") for content in page_contents]
    values = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {len(streams)} /Kids [{''.join(f'{4+2*i} 0 R ' for i in range(len(streams)))}] >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, content in enumerate(streams):
        values.extend((
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] {page_options} "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5+2*index} 0 R >>"
            ).encode(),
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        ))
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, value in enumerate(values, 1):
        offsets.append(len(result))
        result.extend(f"{number} 0 obj\n".encode() + value + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return bytes(result)


def label(text, x, y, size=12):
    return f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET\n"


def notice(final):
    rules = "\n".join(f"60 {y} m 500 {y} l S" for y in (570, 610, 650))
    rules += "\n" + "\n".join(f"{x} 570 m {x} 650 l S" for x in (60, 250, 500))
    page = (
        label("Reference notice", 60, 740, 19) + "\n"
        + label("Model", 75, 627) + label("Condition", 265, 627)
        + label("A007", 75, 588) + label("Only red serials", 265, 588) + rules
    )
    return sample_pdf(page, label(final, 90, 690))


def actor(request: Request):
    actors = {
        ANALYST["Authorization"]: Identity("user-analyst", "alpha", "analyst"),
        REVIEWER["Authorization"]: Identity("user-reviewer", "alpha", "reviewer"),
        OUTSIDE["Authorization"]: Identity("user-peer", "beta", "reviewer"),
    }
    identity = actors.get(request.headers.get("Authorization"))
    if identity is None:
        raise HTTPException(401)
    return identity


def client_for(path):
    app = FastAPI()
    app.include_router(create_router(db_path=path, fixture_path=FIXTURE, resolve_identity=actor))
    app.include_router(create_pdf_router(db_path=path, mysql_url=None, resolve_identity=actor))
    return TestClient(app)


def upload(client, content, **metadata):
    return client.post(PDFS, headers=ANALYST, data={**METADATA, **metadata},
                       files={"file": ("召回型号.pdf", content, "application/pdf")})


def approved_report(client):
    event = client.post(PREFIX + "/events", headers=ANALYST, json={
        "subject": "Example A007", "theme": "电池安全",
        "window_start": "2025-04-01", "window_end": "2025-04-03",
    }).json()["event_id"]
    job = client.post(f"{PREFIX}/events/{event}/research", headers=ANALYST, json={"request_id": "pdf-report"}).json()["job_id"]
    report = client.get(f"{PREFIX}/jobs/{job}", headers=ANALYST).json()["report_id"]
    return f"{PREFIX}/reports/{report}"


def test_text_layer_and_table_row_coordinates():
    data = notice("Return deadline May 16.")
    result = parse_pdf(data, "test-version")
    assert result.page_count == 2
    assert result.warnings == []
    assert [item["ordinal"] for item in result.passages] == list(range(1, len(result.passages) + 1))
    matching, = [item for item in result.passages if item["kind"] == "table_row"]
    assert matching["text"] == "Model: A007 | Condition: Only red serials"
    assert matching["page"] == 1
    x0, y0, x1, y1 = matching["bbox"]
    assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1
    assert any(item["page"] == 2 and item["text"] == "Return deadline May 16." for item in result.passages)
    assert len({item["passage_id"] for item in result.passages}) == len(result.passages)


def test_two_columns_keep_reading_order_and_same_page():
    data = sample_pdf(
        label("Left first", 60, 720) + label("Right first", 355, 720)
        + label("Left second", 60, 704) + label("Right second", 355, 704)
        + label("Left third", 60, 688) + label("Right third", 355, 688),
    )
    result = parse_pdf(data, "columns")
    assert [item["text"] for item in result.passages] == [
        "Left first Left second Left third", "Right first Right second Right third",
    ]
    assert all(item["page"] == 1 and item["extraction"] == "pdf_text" for item in result.passages)
    assert all(item["kind"] == "text" for item in result.passages)
    assert result.warnings


def test_dense_three_columns_keep_narrow_gutters():
    phrases = ("Left warnings include checks and recalls", "Middle rules require notice statements",
               "Right review records the returned orders")
    starts = (45, 222, 399)
    data = sample_pdf("".join(
        label(text, x, y, 9)
        for y in range(740, 280, -10)
        for x, text in zip(starts, phrases)
    ))
    result = parse_pdf(data, "three-columns")
    previous = -1
    for passage in result.passages:
        matching = [index for index, phrase in enumerate(phrases) if phrase in passage["text"]]
        assert len(matching) == 1
        assert matching[0] >= previous
        previous = matching[0]
        x0, _, x1, _ = passage["bbox"]
        assert starts[previous] / 612 - .001 <= x0 < x1 < (starts[previous] + 177) / 612
    assert result.warnings and len(result.passages) <= 9 and previous == 2


def test_dense_two_columns_still_read_in_column_order():
    left = "Left findings and mandatory notices follow the applicable rule"
    right = "Right context and the accompanying record address other concerns"
    data = sample_pdf("".join(
        label(left, 50, y, 9) + label(right, 325, y, 9)
        for y in range(740, 280, -10)
    ))
    result = parse_pdf(data, "dense-two-columns")
    column_sides = [passage["bbox"][0] > .5 for passage in result.passages]
    assert result.warnings and set(column_sides) == {False, True}
    assert column_sides == sorted(column_sides)
    for passage, is_right in zip(result.passages, column_sides):
        expected, other = (right, left) if is_right else (left, right)
        assert expected in passage["text"] and other not in passage["text"]


def test_borderless_table_keeps_row_conditions_together():
    data = sample_pdf("".join(
        label(text, x, y)
        for y, row in [(650, ["Model", "Condition", "Units"]),
                       (626, ["A-807", "Red frames", "8"]),
                       (602, ["K-960", "Blue seats", "4"]),
                       (578, ["M-160", "Yellow trays", "7"])]
        for x, text in zip((65, 225, 390), row)
    ))
    result = parse_pdf(data, "borderless")
    assert [item["text"] for item in result.passages] == [
        "Model: A-807 | Condition: Red frames | Units: 8",
        "Model: K-960 | Condition: Blue seats | Units: 4",
        "Model: M-160 | Condition: Yellow trays | Units: 7",
    ]
    assert all(item["kind"] == "table_row" and item["page"] == 1 for item in result.passages)
    assert any("无边框表格" in message for message in result.warnings)
    with Image.open(BytesIO(render_pdf_page(data, 1))) as preview:
        x0, y0, x1, y1 = result.passages[1]["bbox"]
        pixels = preview.convert("L").crop((x0 * preview.width, y0 * preview.height,
                                             x1 * preview.width, y1 * preview.height))
        assert pixels.getextrema()[0] < 100


@pytest.mark.parametrize("page_options", ["/CropBox [40 90 580 750]", "/Rotate 90"])
def test_preview_bbox_aligns_to_visible_pdf_page(tmp_path, page_options):
    client = client_for(tmp_path / "workspace.sqlite")
    data = sample_pdf(label("A1263", 120, 620), page_options=page_options)
    result = upload(client, data).json()
    path = f"{PDFS}/{result['artifact_id']}/versions/{result['version_id']}/pages/1/image"
    png = client.get(path, headers=ANALYST)
    assert png.status_code == 200
    with Image.open(BytesIO(png.content)) as image:
        passage, = result["passages"]
        x0, y0, x1, y1 = passage["bbox"]
        text = image.convert("L").crop((x0 * image.width, y0 * image.height, x1 * image.width, y1 * image.height))
        assert text.getextrema()[0] < 100


def test_optional_ocr_marks_scanned_passage():
    pytest.importorskip("rapidocr_onnxruntime")
    image = Image.new("RGB", (850, 250), "white")
    ImageDraw.Draw(image).text((95, 70), "MODEL A1263", fill="black", font=ImageFont.load_default(size=66))
    data = BytesIO()
    image.save(data, format="PDF", resolution=100)
    result = parse_pdf(data.getvalue(), "scan")
    identified = [item for item in result.passages if "A1263" in item["text"]]
    assert identified and identified[0]["extraction"] == "ocr"
    assert identified[0]["confidence"] > 0
    assert any("OCR" in message for message in result.warnings)


def test_optional_ocr_recovers_low_contrast_scanned_text():
    pytest.importorskip("rapidocr_onnxruntime")
    image = Image.new("RGB", (840, 360), (203, 203, 203))
    ImageDraw.Draw(image).text((75, 75), "WEAK QT572", fill=(194, 194, 194), font=ImageFont.load_default(size=48))
    data = BytesIO()
    image.filter(ImageFilter.GaussianBlur(2)).save(data, format="PDF", resolution=100)
    result = parse_pdf(data.getvalue(), "faint-scan")
    assert any("QT572" in item["text"] and item["extraction"] == "ocr" for item in result.passages)
    assert any("增强后使用 OCR" in message for message in result.warnings)


def test_optional_ocr_keeps_native_and_raster_provenance_distinct():
    pytest.importorskip("rapidocr_onnxruntime")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    from reportlab.lib.utils import ImageReader

    image = Image.new("RGB", (840, 360), "white")
    ImageDraw.Draw(image).text((75, 75), "GRAPHIC ZX380", fill="black", font=ImageFont.load_default(size=48))
    data = BytesIO()
    pdf = canvas.Canvas(data, pagesize=(540, 720))
    pdf.drawImage(ImageReader(image), 84, 240, width=385, height=275)
    pdf.drawString(84, 625, "Native notification")
    pdf.setFont("Helvetica", 22)
    pdf.drawString(120, 335, "NATIVECAPTION404")
    pdf.save()

    result = parse_pdf(data.getvalue(), "mixed")
    layer = [item for item in result.passages if "NATIVECAPTION404" in item["text"].replace(" ", "")]
    assert len(layer) == 1 and layer[0]["extraction"] == "pdf_text"
    raster, = [item for item in result.passages if "ZX380" in item["text"]]
    assert raster["page"] == 1 and raster["extraction"] == "ocr" and raster["confidence"] > 0
    x0, y0, x1, y1 = raster["bbox"]
    assert 84 / 540 < x0 < x1 < 469 / 540
    assert 205 / 720 < y0 < y1 < 480 / 720
    with Image.open(BytesIO(render_pdf_page(data.getvalue(), 1))) as preview:
        pixels = preview.convert("L").crop((x0 * preview.width, y0 * preview.height,
                                             x1 * preview.width, y1 * preview.height))
        assert pixels.getextrema()[0] < 100


def test_optional_ocr_caps_inference_regions_and_document_pages(monkeypatch):
    pytest.importorskip("rapidocr_onnxruntime")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    from reportlab.lib.utils import ImageReader

    data = BytesIO()
    image = ImageReader(Image.new("RGB", (180, 140), "white"))
    pdf = canvas.Canvas(data, pagesize=(540, 720))
    for _ in range(2):
        pdf.drawString(40, 660, "Native notification")
        for x, y in [(40, 450), (280, 450), (40, 220)]:
            pdf.drawImage(image, x, y, width=180, height=140)
        pdf.showPage()
    pdf.save()
    calls = []

    def observed_ocr(region):
        calls.append(region.size)
        return []

    monkeypatch.setattr(pdf_parse, "MAX_OCR_PAGES", 1)
    monkeypatch.setattr(pdf_parse, "_ocr_image", observed_ocr)
    result = parse_pdf(data.getvalue(), "bounded-mixed")
    assert len(calls) == 2
    assert all(width < 500 and height < 400 for width, height in calls)
    assert len(result.passages) == 2 and all(item["extraction"] == "pdf_text" for item in result.passages)
    assert any("第 1 页只对最大的 2 个图片区域" in message for message in result.warnings)
    assert any("第 2 页超过单文件 OCR 上限" in message for message in result.warnings)


def test_pdf_original_review_freeze_replacement_and_workspace_acl(tmp_path):
    path = tmp_path / "workspace.sqlite"
    client = client_for(path)
    original = notice("Return deadline May 16.")
    updated = notice("Return deadline June 7.")
    first = upload(client, original)
    assert first.status_code == 201, first.text
    first = first.json()
    root = f"{PDFS}/{first['artifact_id']}/versions"
    old = f"{root}/{first['version_id']}"
    assert first["sha256"] == sha256(original).hexdigest()
    assert first["status"] == "pending_review"
    assert upload(client, original).json()["version_id"] == first["version_id"]
    assert client.get(PREFIX + "/documents", headers=ANALYST).json()["documents"] == []
    assert client.get(PDFS, headers=OUTSIDE).json()["artifacts"] == []
    assert client.get(old).status_code == 401
    for suffix in ("", "/download", "/pages/1/image"):
        assert client.get(old + suffix, headers=OUTSIDE).status_code == 404

    png = client.get(old + "/pages/2/image", headers=ANALYST)
    assert png.status_code == 200, png.text if png.status_code != 200 else ""
    with Image.open(BytesIO(png.content)) as image:
        assert image.format == "PNG" and max(image.size) <= 1601
        final, = [item for item in first["passages"] if item["page"] == 2]
        x0, y0, x1, y1 = final["bbox"]
        highlighted = image.convert("L").crop((x0 * image.width, y0 * image.height, x1 * image.width, y1 * image.height))
        assert highlighted.getextrema()[0] < 100
    decision = {"decision": "approve", "reason": "审核型号表和原文区域"}
    assert client.post(old + "/review", headers=ANALYST, json=decision).status_code == 403
    assert client.post(old + "/review", headers=OUTSIDE, json=decision).status_code == 404
    reviewed = client.post(old + "/review", headers=REVIEWER, json=decision)
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["reviewed_by"] == "user-reviewer"
    assert client.post(old + "/review", headers=REVIEWER, json=decision).json()["status"] == "approved"
    report_path = approved_report(client)
    frozen, = client.get(report_path, headers=ANALYST).json()["evidence"]
    assert frozen["artifact_version_id"] == first["version_id"]
    assert frozen["passages"] == first["passages"]

    second = upload(client, updated, artifact_id=first["artifact_id"]).json()
    assert second["version"] == 2 and second["approved_version_id"] == first["version_id"]
    second_path = f"{root}/{second['version_id']}"
    assert client.post(second_path + "/review", headers=REVIEWER, json=decision).json()["approved_version_id"] == second["version_id"]

    # A fresh application still serves both byte streams and the old frozen snapshot.
    client = client_for(path)
    current, = client.get(PREFIX + "/documents", headers=ANALYST).json()["documents"]
    assert current["evidence_id"] == frozen["evidence_id"]
    assert current["artifact_version_id"] == second["version_id"]
    assert client.get(report_path, headers=ANALYST).json()["evidence"] == [frozen]
    assert client.get(old + "/download", headers=ANALYST).content == original
    assert client.get(second_path + "/download", headers=ANALYST).content == updated
    assert [item["version"] for item in client.get(root, headers=ANALYST).json()["versions"]] == [2, 1]


def test_document_validation_and_empty_page_review(tmp_path):
    client = client_for(tmp_path / "workspace.sqlite")
    assert upload(client, b"not a PDF").status_code == 422
    assert upload(client, notice("Test"), authorized="false").status_code == 422
    blank = upload(client, sample_pdf("")).json()
    assert blank["passages"] == [] and blank["warnings"]
    path = f"{PDFS}/{blank['artifact_id']}/versions/{blank['version_id']}"
    assert client.get(path + "/pages/2/image", headers=ANALYST).status_code == 404
    review = {"decision": "approve", "reason": "验证空页限制"}
    assert client.post(path + "/review", headers=REVIEWER, json=review).status_code == 409
    review["decision"] = "reject"
    assert client.post(path + "/review", headers=REVIEWER, json=review).json()["status"] == "rejected"
    assert client.get(PREFIX + "/documents", headers=ANALYST).json()["documents"] == []
