"""Regression coverage for the blocking PR #1 review findings."""

import asyncio
import io
import json
import sys
import threading
import time
import zipfile
from pathlib import Path

import fitz
import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.v2.extraction import _spans_from_rects, _tables_from_page, extract_page
from app.v2.hashing import sha256_bytes
from app.v2.schemas import SCHEMA_VERSION, V2ExtractRequest, V2ExtractResponse
from app.v2.service import run_extraction
from app.v2.service import ExtractionTimeoutError


def _request(**overrides) -> V2ExtractRequest:
    values = {
        "documentId": "document-1",
        "url": "https://docs.tenders-sa.org/docs/test/document.pdf",
    }
    values.update(overrides)
    return V2ExtractRequest.model_validate(values)


def _pdf_bytes(texts: list[str], *, metadata: str | None = None) -> bytes:
    doc = fitz.open()
    for text in texts:
        page = doc.new_page()
        if text:
            page.insert_textbox(fitz.Rect(50, 50, 545, 790), text, fontsize=11)
    if metadata:
        doc.set_metadata({"title": metadata})
    data = doc.tobytes()
    doc.close()
    return data


def _image_pdf(*, colour: list[int], with_character: bool = False) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 400), False)
    pix.clear_with(255)
    pix.set_pixel(0, 0, colour)
    page.insert_image(page.rect, pixmap=pix)
    if with_character:
        page.insert_text((30, 30), "X", fontsize=8)
    data = doc.tobytes()
    doc.close()
    return data


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def _encrypted_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 96), "Protected tender")
    data = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner-password",
        user_pw="user-password",
    )
    doc.close()
    return data


class _Row:
    def __init__(self, cells):
        self.cells = cells


def test_merged_header_spans_multiple_columns():
    rows = [
        _Row([(0, 0, 200, 50), None, (200, 0, 300, 50)]),
        _Row([(0, 50, 100, 100), (100, 50, 200, 100), (200, 50, 300, 100)]),
    ]
    assert _spans_from_rects(rows, 3)[(0, 0)] == (1, 2)


def test_vertically_merged_cell_has_row_span():
    rows = [
        _Row([(0, 0, 100, 100), (100, 0, 200, 50)]),
        _Row([None, (100, 50, 200, 100)]),
    ]
    assert _spans_from_rects(rows, 2)[(0, 0)] == (2, 1)


def test_mixed_merged_and_ordinary_cells_preserve_anchors():
    rows = [
        _Row([(0, 0, 200, 50), None, (200, 0, 300, 50)]),
        _Row([(0, 50, 100, 100), (100, 50, 200, 100), (200, 50, 300, 100)]),
    ]
    spans = _spans_from_rects(rows, 3)
    assert spans[(0, 0)] == (1, 2)
    assert spans[(1, 0)] == (1, 1)
    assert spans[(1, 1)] == (1, 1)


def test_malformed_geometry_is_ignored_safely():
    rows = [_Row([None, "invalid", (0, 0, float("nan"), 10)])]
    assert _spans_from_rects(rows, 3) == {}


def test_malformed_table_does_not_hide_following_valid_table():
    class BadTable:
        col_count = 2
        rows = []
        bbox = (0, 0, 100, 100)

        def extract(self):
            raise ValueError("bad geometry")

    class GoodTable:
        col_count = 2
        rows = [_Row([(0, 0, 50, 50), (50, 0, 100, 50)])]
        bbox = (0, 0, 100, 50)

        def extract(self):
            return [["A", "B"]]

    class FakePage:
        rect = fitz.Rect(0, 0, 200, 200)

        def find_tables(self):
            return type("Found", (), {"tables": [BadTable(), GoodTable()]})()

    tables, warnings = _tables_from_page(FakePage(), 1, True)
    assert len(tables) == 1
    assert [cell.text for cell in tables[0].cells] == ["A", "B"]
    assert warnings == ["table_extraction_failed:p1:t0:ValueError"]


def test_real_merged_table_does_not_crash_endpoint_pipeline():
    doc = fitz.open()
    page = doc.new_page()
    x0, y0, x1, y1 = 60, 150, 460, 300
    page.draw_rect(fitz.Rect(x0, y0, x1, y1))
    page.draw_line((x0, y0 + 50), (x1, y0 + 50))
    page.draw_line((x0 + 200, y0 + 50), (x0 + 200, y1))
    page.insert_text((x0 + 10, y0 + 30), "MERGED HEADER")
    page.insert_text((x0 + 10, y0 + 80), "Left")
    page.insert_text((x0 + 210, y0 + 80), "Right")
    data = doc.tobytes()
    doc.close()

    response = run_extraction(data, "merged.pdf", _request())
    assert response.pages
    assert response.pages[0].tables


def test_document_hash_uses_original_bytes_for_image_only_pdfs():
    first = _image_pdf(colour=[255, 0, 0])
    second = _image_pdf(colour=[0, 0, 255])
    first_result = run_extraction(first, "first.pdf", _request())
    second_result = run_extraction(second, "second.pdf", _request())
    assert first_result.content_sha256 == sha256_bytes(first)
    assert second_result.content_sha256 == sha256_bytes(second)
    assert first_result.content_sha256 != second_result.content_sha256


def test_document_hash_is_budget_independent():
    data = _pdf_bytes(["A" * 300, "B" * 300, "C" * 300])
    short = run_extraction(data, "budget.pdf", _request(maxPages=1))
    long = run_extraction(data, "budget.pdf", _request(maxPages=3))
    assert short.content_sha256 == long.content_sha256 == sha256_bytes(data)
    assert short.partial is True


def test_binary_change_with_same_visible_text_changes_document_hash():
    first = _pdf_bytes(["Identical visible tender text"], metadata="first")
    second = _pdf_bytes(["Identical visible tender text"], metadata="second")
    first_result = run_extraction(first, "first.pdf", _request())
    second_result = run_extraction(second, "second.pdf", _request())
    assert first_result.plain_text == second_result.plain_text
    assert first_result.content_sha256 != second_result.content_sha256
    assert first_result.pages[0].content_sha256 == second_result.pages[0].content_sha256


def test_blank_page_is_not_scanned_and_does_not_require_ocr():
    result = run_extraction(_pdf_bytes([""]), "blank.pdf", _request())
    page = result.pages[0]
    assert page.is_blank is True
    assert page.scanned is False
    assert page.requires_ocr is False
    assert page.extraction_method == "digital"
    assert page.extraction_confidence == 1.0


def test_image_only_page_is_scanned_without_claiming_ocr():
    result = run_extraction(_image_pdf(colour=[255, 0, 0]), "scan.pdf", _request())
    page = result.pages[0]
    assert page.is_blank is False
    assert page.scanned is True
    assert page.requires_ocr is True
    assert page.extraction_method == "digital"
    assert page.extraction_confidence == 0.0


def test_full_page_image_with_one_character_is_low_confidence_scanned():
    result = run_extraction(
        _image_pdf(colour=[0, 255, 0], with_character=True),
        "one-char.pdf",
        _request(),
    )
    page = result.pages[0]
    assert page.scanned is True
    assert page.requires_ocr is True
    assert page.extraction_method == "digital"
    assert page.extraction_confidence < 0.65


def test_normal_digital_page_has_signal_based_high_confidence():
    text = "Normal digital tender text with sufficient meaningful characters. " * 8
    page = run_extraction(_pdf_bytes([text]), "digital.pdf", _request()).pages[0]
    assert page.is_blank is False
    assert page.scanned is False
    assert page.requires_ocr is False
    assert page.extraction_method == "digital"
    assert 0.65 <= page.extraction_confidence <= 1.0
    assert page.extraction_confidence != 0.97


def test_mixed_page_classification_is_independent():
    digital = _pdf_bytes(["Digital tender content with enough meaningful characters. " * 6])
    digital_doc = fitz.open(stream=digital, filetype="pdf")
    scan_doc = fitz.open(stream=_image_pdf(colour=[1, 2, 3]), filetype="pdf")
    combined = fitz.open()
    combined.insert_pdf(digital_doc)
    combined.insert_pdf(scan_doc)
    data = combined.tobytes()
    digital_doc.close()
    scan_doc.close()
    combined.close()

    result = run_extraction(data, "mixed.pdf", _request())
    assert result.pages[0].requires_ocr is False
    assert result.pages[1].requires_ocr is True
    assert result.pages[1].extraction_method == "digital"


def test_parser_warning_page_requires_ocr_without_being_blank():
    class FailingParserPage:
        rect = fitz.Rect(0, 0, 595, 842)

        def get_text(self, _format):
            raise RuntimeError("parser failed")

        def get_images(self, full=True):
            return []

        def get_drawings(self):
            return [{"rect": self.rect}]

    page = extract_page(FailingParserPage(), 1, include_tables=False)
    assert page.is_blank is False
    assert page.scanned is False
    assert page.requires_ocr is True
    assert page.extraction_method == "digital"
    assert page.extraction_confidence == 0.0
    assert any("text_parser_failed" in warning for warning in page.warnings)


def _column_pdf(*, columns: int = 2, heading: bool = True, footer: bool = True) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    if heading:
        page.insert_textbox(fitz.Rect(50, 40, 545, 80), "FULL WIDTH HEADING", fontsize=12)
    x_positions = [60, 240, 420] if columns == 3 else [60, 330]
    for column, x in enumerate(x_positions[:columns]):
        page.insert_text((x, 160), f"COLUMN {column + 1} FIRST")
        page.insert_text((x, 210 + (column * 30)), f"COLUMN {column + 1} SECOND")
    if footer:
        page.insert_textbox(fitz.Rect(50, 720, 545, 760), "FULL WIDTH FOOTER", fontsize=10)
    data = doc.tobytes()
    doc.close()
    return data


def _block_texts(data: bytes) -> list[str]:
    response = run_extraction(data, "columns.pdf", _request())
    return [block.text for block in response.pages[0].blocks if block.text]


def test_two_column_reading_order_groups_left_before_right():
    texts = _block_texts(_column_pdf(heading=False, footer=False))
    assert texts.index("COLUMN 1 SECOND") < texts.index("COLUMN 2 FIRST")


def test_full_width_heading_and_footer_frame_columns():
    texts = _block_texts(_column_pdf())
    assert texts[0] == "FULL WIDTH HEADING"
    assert texts[-1] == "FULL WIDTH FOOTER"
    assert texts.index("COLUMN 1 SECOND") < texts.index("COLUMN 2 FIRST")


def test_three_column_reading_order_is_supported():
    texts = _block_texts(_column_pdf(columns=3))
    assert texts.index("COLUMN 1 SECOND") < texts.index("COLUMN 2 FIRST")
    assert texts.index("COLUMN 2 SECOND") < texts.index("COLUMN 3 FIRST")


def test_unequal_column_lengths_do_not_interleave():
    doc = fitz.open()
    page = doc.new_page()
    for index, y in enumerate((140, 190, 240), start=1):
        page.insert_text((60, y), f"LEFT {index}")
    page.insert_text((330, 140), "RIGHT 1")
    data = doc.tobytes()
    doc.close()
    texts = _block_texts(data)
    assert texts.index("LEFT 3") < texts.index("RIGHT 1")


def test_single_column_order_remains_top_to_bottom():
    data = _pdf_bytes(["First line\nSecond line\nThird line"])
    texts = _block_texts(data)
    assert "First line" in "\n".join(texts)
    assert "Third line" in "\n".join(texts)


def test_archive_records_all_members_after_budget_exhaustion():
    archive = _zip_bytes([
        ("one.pdf", _pdf_bytes(["First member content"])),
        ("two.pdf", _pdf_bytes(["Second member content"])),
        ("three.pdf", _pdf_bytes(["Third member content"])),
    ])
    result = run_extraction(archive, "pack.zip", _request(maxPages=1))
    statuses = [member.status for member in result.members]
    assert statuses == ["extracted", "skipped_budget", "skipped_budget"]
    assert result.budget.total_members == 3
    assert result.budget.processed_members == 1
    assert result.budget.excluded_members == 2
    assert result.budget.total_pages == 3
    assert result.budget.excluded_page_count == 2
    assert result.budget.excluded_page_numbers == [2, 3]


def test_archive_distinguishes_unsupported_unsafe_corrupt_and_encrypted():
    archive = _zip_bytes([
        ("valid.pdf", _pdf_bytes(["Valid member"])),
        ("logo.png", b"PNG"),
        ("../unsafe.pdf", _pdf_bytes(["Unsafe path"])),
        ("corrupt.pdf", b"%PDF corrupt"),
        ("encrypted.pdf", _encrypted_pdf()),
    ])
    result = run_extraction(archive, "pack.zip", _request())
    statuses = {member.member_file_name: member.status for member in result.members}
    assert statuses == {
        "valid.pdf": "extracted",
        "logo.png": "unsupported_format",
        "../unsafe.pdf": "unsafe_archive_path",
        "corrupt.pdf": "corrupt_member",
        "encrypted.pdf": "encrypted_member",
    }
    assert result.partial is True


def test_canonical_contract_fixture_validates_strictly():
    fixture_path = Path(__file__).parent / "fixtures" / "layout-document-v1.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    parsed = V2ExtractResponse.model_validate(fixture)
    assert parsed.model_dump(by_alias=True, exclude_none=True) == fixture

    fixture["unexpectedField"] = True
    with pytest.raises(ValidationError):
        V2ExtractResponse.model_validate(fixture)


@pytest.mark.asyncio
async def test_blocking_extraction_runs_off_the_event_loop(monkeypatch):
    import app.v2.router as router_module

    def slow_extraction(*_args):
        time.sleep(0.08)
        return "complete"

    monkeypatch.setattr(router_module, "run_extraction", slow_extraction)
    task = asyncio.create_task(
        router_module._run_bounded_extraction(b"data", "doc.pdf", _request(timeoutMs=500))
    )
    await asyncio.sleep(0.02)
    assert task.done() is False
    assert await task == "complete"


@pytest.mark.asyncio
async def test_concurrent_extractions_respect_configured_limit(monkeypatch):
    import app.v2.router as router_module

    state = {"active": 0, "peak": 0}
    state_lock = threading.Lock()

    def measured_extraction(*_args):
        with state_lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.04)
        with state_lock:
            state["active"] -= 1
        return "complete"

    monkeypatch.setattr(router_module, "run_extraction", measured_extraction)
    results = await asyncio.gather(*[
        router_module._run_bounded_extraction(b"data", f"{index}.pdf", _request(timeoutMs=1000))
        for index in range(router_module.MAX_CONCURRENT_EXTRACTIONS * 2)
    ])
    assert all(result == "complete" for result in results)
    assert state["peak"] <= router_module.MAX_CONCURRENT_EXTRACTIONS


@pytest.mark.asyncio
async def test_timeout_does_not_create_unbounded_background_work(monkeypatch):
    import app.v2.router as router_module

    state = {"started": 0}
    state_lock = threading.Lock()

    def slow_extraction(*_args):
        with state_lock:
            state["started"] += 1
        time.sleep(0.08)
        return "late"

    monkeypatch.setattr(router_module, "run_extraction", slow_extraction)
    results = await asyncio.gather(*[
        router_module._run_bounded_extraction(b"data", f"{index}.pdf", _request(timeoutMs=10))
        for index in range(router_module.MAX_CONCURRENT_EXTRACTIONS + 2)
    ], return_exceptions=True)
    assert all(isinstance(result, ExtractionTimeoutError) for result in results)
    assert state["started"] <= router_module.MAX_CONCURRENT_EXTRACTIONS
    await asyncio.sleep(0.1)


def _route_client(monkeypatch, document_bytes: bytes):
    from fastapi.testclient import TestClient
    from app.main import app

    async def fake_fetch(_url: str) -> bytes:
        return document_bytes

    monkeypatch.setattr("app.main._fetch_document_from_url", fake_fetch)
    return TestClient(app)


def test_route_maps_invalid_request_to_400(monkeypatch):
    client = _route_client(monkeypatch, b"unused")
    response = client.post("/v1/analysis-layout", json={})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_request"


def test_route_maps_unsupported_media_to_415(monkeypatch):
    client = _route_client(monkeypatch, b"\x89PNG\r\n")
    response = client.post(
        "/v1/analysis-layout",
        json={
            "documentId": "unsupported",
            "url": "https://docs.tenders-sa.org/logo.png",
            "fileName": "logo.png",
        },
    )
    assert response.status_code == 415
    assert response.json()["detail"]["code"] == "unsupported_media_type"


def test_route_maps_invalid_pdf_structure_to_422(monkeypatch):
    client = _route_client(monkeypatch, b"%PDF corrupt")
    response = client.post(
        "/v1/analysis-layout",
        json={"documentId": "corrupt", "url": "https://docs.tenders-sa.org/corrupt.pdf"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "unsafe_document_structure"


def test_route_maps_remote_failure_to_502(monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from app.main import app

    async def failed_fetch(_url: str) -> bytes:
        raise HTTPException(status_code=422, detail="Failed to fetch URL: HTTP 503")

    monkeypatch.setattr("app.main._fetch_document_from_url", failed_fetch)
    response = TestClient(app).post(
        "/v1/analysis-layout",
        json={"documentId": "remote", "url": "https://docs.tenders-sa.org/remote.pdf"},
    )
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "remote_document_unavailable"


def test_route_maps_extraction_timeout_to_504(monkeypatch):
    import app.v2.router as router_module

    async def timed_out(*_args):
        raise ExtractionTimeoutError("timed out")

    monkeypatch.setattr(router_module, "_run_bounded_extraction", timed_out)
    client = _route_client(monkeypatch, _pdf_bytes(["Timeout fixture text"]))
    response = client.post(
        "/v1/analysis-layout",
        json={"documentId": "timeout", "url": "https://docs.tenders-sa.org/timeout.pdf"},
    )
    assert response.status_code == 504
    assert response.json()["detail"]["code"] == "extraction_timeout"


def test_route_maps_unexpected_failure_to_sanitized_500(monkeypatch):
    import app.v2.router as router_module

    async def unexpected(*_args):
        raise RuntimeError("secret raw document content")

    monkeypatch.setattr(router_module, "_run_bounded_extraction", unexpected)
    client = _route_client(monkeypatch, _pdf_bytes(["Failure fixture text"]))
    response = client.post(
        "/v1/analysis-layout",
        json={"documentId": "failure", "url": "https://docs.tenders-sa.org/failure.pdf"},
    )
    assert response.status_code == 500
    body = response.json()
    assert body["detail"]["code"] == "internal_error"
    assert "secret" not in json.dumps(body)


# =========================================================================
# Spec: layout-extraction-contract §5 — no `null` on the wire
#
# Pydantic serializes an unset ``Optional[...]`` as JSON ``null``, but the
# TypeScript consumer validates with zod, whose ``.optional()`` accepts
# ``undefined`` and rejects ``null``. Single-file documents set
# ``source_member_name`` and ``archive_file_name`` to None, so the consumer's
# parse failed for plain PDFs while ZIP archives parsed cleanly.
# ``response_model_exclude_none=True`` omits those keys instead.
# =========================================================================


def _iter_null_paths(node, path=""):
    """Yield the dotted path of every JSON null in a decoded response body."""
    if node is None:
        yield path or "<root>"
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _iter_null_paths(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _iter_null_paths(value, f"{path}[{index}]")


def test_single_file_response_contains_no_nulls(monkeypatch):
    """A plain PDF is the case that broke the consumer: it has no archive."""
    client = _route_client(monkeypatch, _pdf_bytes(["Tender notice", "Scope of work"]))
    response = client.post(
        "/v1/analysis-layout",
        json={"documentId": "single", "url": "https://docs.tenders-sa.org/single.pdf"},
    )

    assert response.status_code == 200
    body = response.json()

    assert list(_iter_null_paths(body)) == []

    # The keys are omitted, not null — this is exactly what zod `.optional()` wants.
    assert "sourceMemberName" not in body["pages"][0]
    assert "archiveFileName" not in body["members"][0]


def test_archive_response_still_carries_member_provenance(monkeypatch):
    """The ZIP path already worked; exclude_none must not strip real values."""
    archive = _zip_bytes([("specification.pdf", _pdf_bytes(["Archive member text"]))])
    client = _route_client(monkeypatch, archive)
    response = client.post(
        "/v1/analysis-layout",
        json={
            "documentId": "archive",
            "url": "https://docs.tenders-sa.org/pack.zip",
            "fileName": "pack.zip",
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert list(_iter_null_paths(body)) == []
    assert body["pages"][0]["sourceMemberName"] == "specification.pdf"
    assert body["members"][0]["archiveFileName"] == "pack.zip"


def test_v2_alias_matches_v1_response_shape(monkeypatch):
    """`/v2/extract-layout` is an alias — same handler, same key set."""
    document = _pdf_bytes(["Alias fixture text"])
    payload = {"documentId": "alias", "url": "https://docs.tenders-sa.org/alias.pdf"}

    v1 = _route_client(monkeypatch, document).post("/v1/analysis-layout", json=payload)
    v2 = _route_client(monkeypatch, document).post("/v2/extract-layout", json=payload)

    assert v1.status_code == v2.status_code == 200
    assert v1.json() == v2.json()
    assert v2.json()["schemaVersion"] == SCHEMA_VERSION
