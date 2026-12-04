"""Extract page-local evidence passages from a bounded PDF."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from itertools import chain, groupby
from math import ceil, floor, isfinite
from statistics import median
from threading import Lock

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFSyntaxError
from pdfminer.pdftypes import PDFException
from pdfplumber.utils.exceptions import MalformedPDFException
from PIL import ImageFilter, ImageOps

MAX_BYTES = 8 * 1024 * 1024
MAX_PAGES = 120
MAX_PASSAGES = 400
MAX_CHARS = 128 * 1024
MAX_PAGE_WORDS = 12_000
MAX_OCR_PAGES = 12
PASSAGE_CHARS = 950
PARSER_VERSION = "pdfplumber-0.11.11-v4"
MIN_OCR_REGION_FRACTION = .06
MAX_OCR_REGIONS = 2
MIN_SCAN_CONFIDENCE = .85
_DATA_CELL = re.compile(r"(?=.*[0-9])[+-]?[A-Za-z0-9]+(?:[-./][A-Za-z0-9]+)*%?")
_RENDER_LOCK = Lock()
_OCR_LOCK = Lock()
_ocr_engine = None


class InvalidPdf(ValueError):
    pass


@dataclass(frozen=True)
class ParsedPdf:
    page_count: int
    passages: list[dict]
    warnings: list[str]


@dataclass(frozen=True)
class Block:
    text: str
    bbox: tuple[float, float, float, float]
    kind: str = "text"
    font_size: float = 0
    bold: bool = False
    confidence: float | None = None


def _bounds(boxes):
    return (
        min(box[0] for box in boxes), min(box[1] for box in boxes),
        max(box[2] for box in boxes), max(box[3] for box in boxes),
    )


def _normalized_bbox(block, page_box):
    left, top, right, bottom = page_box
    width, height = right - left, bottom - top
    x0, y0, x1, y1 = block.bbox
    result = [
        round(max(0.0, min(1.0, value)), 6)
        for value in ((x0 - left) / width, (y0 - top) / height, (x1 - left) / width, (y1 - top) / height)
    ]
    if result[0] >= result[2] or result[1] >= result[3]:
        return None
    return result


def _table_blocks(page):
    for table in page.find_tables():
        rows = table.extract()
        if not rows:
            continue
        header = [" ".join((cell or "").split()) for cell in rows[0]]
        if len([value for value in header if value]) < 2 or len(rows) < 2:
            continue
        for cells, row in zip(rows[1:], table.rows[1:], strict=True):
            values = [" ".join((cell or "").split()) for cell in cells]
            labelled = [f"{label}: {value}" if label else value for label, value in zip(header, values) if value]
            if labelled:
                yield Block(" | ".join(labelled), row.bbox, "table_row"), table.bbox


def _split_line(words, gap_limit):
    groups = [[]]
    for word in sorted(words, key=lambda item: item["x0"]):
        if groups[-1] and word["x0"] - groups[-1][-1]["x1"] > gap_limit:
            groups.append([])
        groups[-1].append(word)
    return [
        Block(
            " ".join(word["text"] for word in group),
            _bounds([(word["x0"], word["top"], word["x1"], word["bottom"]) for word in group]),
            font_size=median(word["size"] for word in group),
            bold=all("bold" in char["fontname"].casefold() for word in group for char in word["chars"]),
        )
        for group in groups
    ]


def _borderless_rows(segments):
    """Group aligned rows only when typography or data cells distinguish the header."""
    result = []
    cursor = 0
    inferred = False
    while cursor < len(segments):
        header = segments[cursor]
        data = segments[cursor + 1:cursor + 3]
        if (
            len(data) < 2 or not 2 <= len(header) <= 8 or any(len(cell.text) > 40 for cell in header)
            or not _aligned_row(header, header, data[0]) or not _aligned_row(header, data[0], data[1])
        ):
            result.append(header)
            cursor += 1
            continue
        styled_header = all(cell.bold for cell in header) and all(not all(cell.bold for cell in row) for row in data)
        data_columns = [
            index for index, name in enumerate(header)
            if not _DATA_CELL.fullmatch(name.text) and all(_DATA_CELL.fullmatch(row[index].text) for row in data)
        ]
        if not (styled_header or data_columns):
            result.append(header)
            cursor += 1
            continue
        inferred = True
        cursor += 3
        while cursor < len(segments):
            row = segments[cursor]
            if not _aligned_row(header, data[-1], row) or all(cell.bold for cell in row):
                break
            if data_columns and not styled_header and not all(_DATA_CELL.fullmatch(row[i].text) for i in data_columns):
                break
            data.append(row)
            cursor += 1
        for row in data:
            text = " | ".join(f"{name.text}: {cell.text}" for name, cell in zip(header, row))
            result.append([Block(text, _bounds([cell.bbox for cell in row]), "table_row")])
    return result, inferred


def _aligned_row(header, previous, row):
    gap = row[0].bbox[1] - previous[0].bbox[1]
    return (
        len(row) == len(header) and 10 <= gap <= 36
        and all(abs(cell.bbox[0] - name.bbox[0]) <= 5 for name, cell in zip(header, row))
    )


def _dense_three_column_gutters(rows, page):
    row_count = len(rows)
    if row_count < 40:
        return []
    left, width = page.bbox[0], page.width

    def crossings(x):
        return sum(any(word["x0"] < x < word["x1"] for word in row) for row in rows)

    # A clear central gutter is evidence for the ordinary two-column layout.
    if min(crossings(left + width * fraction) for fraction in (.48, .50, .52)) < .30 * row_count:
        return []
    gutters = []
    for fraction in (.35, .64):
        nominal = left + width * fraction
        start, stop = round(nominal - .065 * width), round(nominal + .065 * width)
        step = max(1, ceil((stop - start) / 96))

        def rank(x):
            nearby_left = sum(any(0 <= x - word["x1"] <= 18 for word in row) for row in rows)
            nearby_right = sum(any(0 <= word["x0"] - x <= 18 for word in row) for row in rows)
            return crossings(x), -min(nearby_left, nearby_right), abs(nominal - x)

        candidates = range(start, stop, step)
        if not candidates:
            return []
        cut = min(candidates, key=rank)
        crossed, negative_nearby, _ = rank(cut)
        if crossed > .23 * row_count or -negative_nearby < .10 * row_count:
            return []
        gutters.append(cut)
    return gutters


def _split_three_column_line(row, gutters, gap_limit):
    if any(word["x0"] + 3 < cut < word["x1"] - 3 for word in row for cut in gutters):
        return _split_line(row, gap_limit)
    ordered = sorted(row, key=lambda word: word["x0"])
    return [
        block
        for _, words in groupby(ordered, key=lambda word: bisect_right(gutters, (word["x0"] + word["x1"]) / 2))
        for block in _split_line(list(words), gap_limit)
    ]


def _order_columns(blocks, gutters, crossing_padding):
    # Wide headings and tables delimit reading regions.
    ordered, region = [], []

    def column_key(block):
        return bisect_right(gutters, block.bbox[0]), block.bbox[1]

    for block in blocks:
        if block.kind == "table_row" or any(
            block.bbox[0] + crossing_padding < cut < block.bbox[2] - crossing_padding for cut in gutters
        ):
            ordered.extend(sorted(region, key=column_key))
            region.clear()
            ordered.append(block)
        else:
            region.append(block)
    ordered.extend(sorted(region, key=column_key))
    return ordered


def _page_blocks(page):
    words = page.extract_words(extra_attrs=["size"], return_chars=True)
    if len(words) > MAX_PAGE_WORDS:
        raise InvalidPdf("PDF 单页文字量超过处理上限")
    if not words:
        return [], False, False
    tables = list(_table_blocks(page))
    table_boxes = set(box for _, box in tables)
    words = [
        word for word in words
        if not any(
            box[0] <= (word["x0"] + word["x1"]) / 2 <= box[2]
            and box[1] <= (word["top"] + word["bottom"]) / 2 <= box[3]
            for box in table_boxes
        )
    ]
    rows = []
    for word in sorted(words, key=lambda item: item["top"]):
        if not rows or word["top"] - rows[-1][0]["top"] > 3:
            rows.append([])
        rows[-1].append(word)
    gap_limit = max(22, page.width * .04)
    gutters = _dense_three_column_gutters(rows, page)
    if gutters:
        segments = [_split_three_column_line(row, gutters, gap_limit) for row in rows]
    else:
        segments = [_split_line(row, gap_limit) for row in rows]
    segments, inferred = _borderless_rows(segments)
    center = (page.bbox[0] + page.bbox[2]) / 2
    columns = bool(gutters) or any(
        any(block.bbox[2] < center for block in row) and any(block.bbox[0] > center for block in row)
        for row in segments
    )
    blocks = [block for row in segments for block in row] + [block for block, _ in tables]
    blocks.sort(key=lambda item: (item.bbox[1], item.bbox[0]))
    if not columns:
        return blocks, False, inferred
    return _order_columns(blocks, gutters or [center], crossing_padding=3 if gutters else 0), True, inferred


def _page_passages(blocks):
    body_sizes = [block.font_size for block in blocks if block.font_size]
    body_size = median(body_sizes) if body_sizes else 0
    current = []
    heading = None
    for block in blocks:
        is_heading = bool(body_size and block.font_size >= body_size * 1.25 and len(block.text) < 120)
        if current and (
            is_heading or block.kind == "table_row" or current[-1].kind == "table_row"
            or block.bbox[1] - current[-1].bbox[3] > max(8, body_size * .8)
            or block.bbox[1] < current[-1].bbox[1]
            or abs(block.bbox[0] - current[-1].bbox[0]) > 40
            or sum(len(item.text) + 1 for item in current) + len(block.text) > PASSAGE_CHARS
        ):
            yield current, heading
            current = []
        if is_heading:
            heading = block.text
        current.append(block)
    if current:
        yield current, heading


def _bounded_text(text):
    while len(text) > PASSAGE_CHARS:
        matches = list(re.finditer(r"[。！？!?]|\s+", text[:PASSAGE_CHARS]))
        boundary = matches[-1].end() if matches and matches[-1].end() >= PASSAGE_CHARS // 2 else PASSAGE_CHARS
        yield text[:boundary].strip()
        text = text[boundary:].lstrip()
    if text:
        yield text


def _page_image(page, max_pixels_on_side, max_dpi):
    left, top, right, bottom = page.cropbox
    resolution = min(max_dpi, 72 * max_pixels_on_side / max(right - left, bottom - top))
    with _RENDER_LOCK:
        return page.to_image(resolution=resolution, antialias=True).original


def _ocr_image(image):
    import numpy as np

    with _OCR_LOCK:
        results, _ = _ocr_engine(np.asarray(image)[:, :, ::-1].copy())
    return [(polygon, text.strip(), confidence) for polygon, text, confidence in results or []
            if text.strip() and isfinite(confidence)]


def _scan_results(image):
    results = _ocr_image(image)
    if results and all(result[2] >= MIN_SCAN_CONFIDENCE for result in results):
        return results, False
    with image.convert("L") as gray:
        with ImageOps.autocontrast(gray, cutoff=1) as contrast:
            with contrast.filter(ImageFilter.UnsharpMask(radius=1, percent=135, threshold=2)) as sharpened:
                with sharpened.convert("RGB") as prepared:
                    recovered = _ocr_image(prepared)
    if sum(result[2] for result in recovered) > sum(result[2] for result in results):
        return recovered, True
    return results, False


def _intersection(box, other):
    return max(box[0], other[0]), max(box[1], other[1]), min(box[2], other[2]), min(box[3], other[3])


def _area(box):
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def _image_regions(page):
    bounds = page.cropbox
    min_area = _area(bounds) * MIN_OCR_REGION_FRACTION
    boxes = []
    for image in page.images:
        box = _intersection(bounds, (image["x0"], image["top"], image["x1"], image["bottom"]))
        if _area(box) >= min_area and min(box[2] - box[0], box[3] - box[1]) >= 36:
            boxes.append(box)
    regions = []
    for box in sorted(boxes, key=_area, reverse=True):
        if not any(_area(_intersection(box, earlier)) >= .8 * _area(box) for earlier in regions):
            regions.append(box)
        if len(regions) > MAX_OCR_REGIONS:
            break
    return regions


def _ocr_blocks(page, regions, layer_blocks):
    global _ocr_engine
    from rapidocr_onnxruntime import RapidOCR

    with _OCR_LOCK:
        if _ocr_engine is None:
            _ocr_engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)

    left, top, right, bottom = page.cropbox
    mixed = bool(layer_blocks)
    enhanced = False
    blocks = []
    eligible = regions[:MAX_OCR_REGIONS] if mixed else [page.cropbox]
    with _page_image(page, 2000, 165) as image:
        x_scale = (right - left) / image.width
        y_scale = (bottom - top) / image.height
        for x0, y0, x1, y1 in eligible:
            start_x, start_y = floor((x0 - left) / x_scale), floor((y0 - top) / y_scale)
            end_x = min(image.width, ceil((x1 - left) / x_scale))
            end_y = min(image.height, ceil((y1 - top) / y_scale))
            with image.crop((start_x, start_y, end_x, end_y)) as region:
                if mixed:
                    results = _ocr_image(region)
                else:
                    results, enhanced = _scan_results(region)
            for polygon, text, confidence in results:
                xs, ys = zip(*polygon)
                bbox = (
                    left + (start_x + min(xs)) * x_scale, top + (start_y + min(ys)) * y_scale,
                    left + (start_x + max(xs)) * x_scale, top + (start_y + max(ys)) * y_scale,
                )
                area = _area(bbox)
                if area and not any(
                    _area(_intersection(bbox, previous.bbox)) >= .5 * area
                    for previous in chain(layer_blocks, blocks)
                ):
                    blocks.append(Block(text, bbox, confidence=max(0.0, min(1.0, float(confidence)))))
    return sorted(blocks, key=lambda block: (block.bbox[1], block.bbox[0])), enhanced


def parse_pdf(content: bytes, version_id: str) -> ParsedPdf:
    if not content.startswith(b"%PDF-"):
        raise InvalidPdf("无法读取 PDF 文件")
    passages, warnings = [], []
    char_count = 0
    scan_count = 0
    try:
        with pdfplumber.open(BytesIO(content)) as pdf:
            page_count = len(pdf.pages)
            if not 1 <= page_count <= MAX_PAGES:
                raise InvalidPdf(f"PDF 须包含 1 至 {MAX_PAGES} 页")
            for page in pdf.pages:
                crop = page.cropbox
                if not all(isfinite(value) for value in crop) or crop[0] >= crop[2] or crop[1] >= crop[3]:
                    raise InvalidPdf("PDF 页面尺寸无效")
                visible = page if page.bbox == crop else page.crop(crop, strict=False)
                blocks, columns, inferred = _page_blocks(visible)
                ocr = []
                regions = _image_regions(visible) if blocks else []
                if regions or (not blocks and visible.images):
                    if scan_count < MAX_OCR_PAGES:
                        scan_count += 1
                        try:
                            ocr, enhanced = _ocr_blocks(page, regions, blocks)
                            if ocr:
                                mode = "增强后使用 OCR" if enhanced else "已使用 OCR"
                                warnings.append(f"第 {page.page_number} 页{mode}，请核对识别结果")
                            elif not blocks:
                                warnings.append(f"第 {page.page_number} 页OCR 未识别出文字")
                            if len(regions) > MAX_OCR_REGIONS:
                                warnings.append(f"第 {page.page_number} 页只对最大的 {MAX_OCR_REGIONS} 个图片区域执行 OCR")
                        except ImportError:
                            warnings.append(f"第 {page.page_number} 页含图片区域，未启用 OCR")
                        except (MalformedPDFException, OSError, RuntimeError):
                            warnings.append(f"第 {page.page_number} 页OCR 处理失败，请检查原页")
                    else:
                        warnings.append(f"第 {page.page_number} 页超过单文件 OCR 上限 {MAX_OCR_PAGES} 页")
                elif not blocks:
                    warnings.append(f"第 {page.page_number} 页没有可提取的文字层")
                if columns:
                    warnings.append(f"第 {page.page_number} 页存在多栏，请核对阅读顺序")
                if inferred:
                    warnings.append(f"第 {page.page_number} 页按列对齐推断无边框表格，请核对行列对应关系")
                if any(re.search(r"\(cid:\d+\)", block.text) for block in blocks):
                    warnings.append(f"第 {page.page_number} 页有无法映射的字体字符，请核对原页")
                page_passages = [*_page_passages(blocks), *_page_passages(ocr)]
                if ocr and not columns:
                    page_passages.sort(key=lambda item: (item[0][0].bbox[1], item[0][0].bbox[0]))
                for pieces, heading in page_passages:
                    bbox = _normalized_bbox(Block("", _bounds([item.bbox for item in pieces])), crop)
                    if bbox is None:
                        continue
                    for text in _bounded_text(" ".join(item.text for item in pieces)):
                        ordinal = len(passages) + 1
                        char_count += len(text)
                        if ordinal > MAX_PASSAGES:
                            raise InvalidPdf(f"PDF 可索引片段超过 {MAX_PASSAGES} 个，请拆分文件后再导入")
                        if char_count > MAX_CHARS:
                            raise InvalidPdf(f"PDF 可索引文字超过 {MAX_CHARS} 字符，请拆分文件后再导入")
                        passage_id = sha256(f"{version_id}:{ordinal}".encode()).hexdigest()[:32]
                        ocr_scores = [item.confidence for item in pieces if item.confidence is not None]
                        passages.append({
                            "passage_id": passage_id, "page": page.page_number, "bbox": bbox,
                            "text": text, "kind": pieces[0].kind, "heading": heading, "ordinal": ordinal,
                            "extraction": "ocr" if ocr_scores else "pdf_text",
                            "confidence": min(ocr_scores) if ocr_scores else None,
                        })
                page.close()
    except PDFEncryptionError as error:
        raise InvalidPdf("暂不支持加密 PDF") from error
    except (PDFSyntaxError, PDFException, OSError, KeyError, TypeError, ValueError) as error:
        if isinstance(error, InvalidPdf):
            raise
        raise InvalidPdf("PDF 结构损坏或暂不支持") from error
    return ParsedPdf(page_count, passages, warnings)


def render_pdf_page(content: bytes, page_number: int) -> bytes:
    try:
        with pdfplumber.open(BytesIO(content)) as pdf:
            page = pdf.pages[page_number - 1]
            with _page_image(page, 1600, 120) as image:
                output = BytesIO()
                image.save(output, format="PNG")
                return output.getvalue()
    except (MalformedPDFException, PDFException, OSError, RuntimeError) as error:
        raise InvalidPdf("暂时无法预览原页，可下载原件核对") from error
