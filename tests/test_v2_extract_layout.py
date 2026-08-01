"""Tests for the additive ``POST /v2/extract-layout`` endpoint.

All fixtures are generated inline (no external URLs, no live OCR).
Covers the 22 requirements from the v2 prompt.
"""

import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
import fitz  # PyMuPDF

from app.v2.budget import (
    MAX_CHARACTERS_EXCEEDED,
    MAX_PAGES_EXCEEDED,
    TIMEOUT_EXCEEDED,
    BudgetTracker,
)
from app.v2.hashing import sha256_bytes, sha256_text
from app.v2.schemas import EXTRACTION_PROFILE, SCHEMA_VERSION, V2ExtractRequest
from app.v2.service import V2ExtractionError, run_extraction


# =========================================================================
# Fixture helpers
# =========================================================================


def _pdf_bytes(pages: int = 1, text: str = "Tender for road maintenance") -> bytes:
    """Create a multi-page PDF with the same text on every page."""
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page()
        if len(text) > 200:
            page.insert_textbox(fitz.Rect(50, 50, 550, 750), text, fontsize=9)
        else:
            page.insert_text((72, 96), text, fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _pdf_bytes_varied(pages: int) -> bytes:
    """Create a PDF where each page has unique text (page N)."""
    doc = fitz.open()
    for n in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((72, 96), f"Content of page number {n}", fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _mixed_digital_scanned_pdf() -> bytes:
    """Page 1 digital, page 2 scanned (image-only), page 3 digital."""
    doc = fitz.open()
    page1 = doc.new_page()
    page1.insert_text((72, 96), "Digital page one", fontsize=12)

    page2 = doc.new_page()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), 0)
    page2.insert_image(fitz.Rect(50, 50, 150, 150), pixmap=pix)

    page3 = doc.new_page()
    page3.insert_text((72, 96), "Digital page three", fontsize=12)

    data = doc.tobytes()
    doc.close()
    return data


def _table_pdf() -> bytes:
    """PDF with a ruled 2x2 table plus a heading."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 96), "EVALUATION CRITERIA", fontsize=12)

    x0, y0 = 72, 220
    x1, y1 = 472, 360
    cols = [x0, x0 + 200, x1]
    rows = [y0, y0 + 50, y0 + 100, y1]
    for cx in cols:
        page.draw_line((cx, y0), (cx, y1))
    for ry in rows:
        page.draw_line((x0, ry), (x1, ry))
    page.insert_text((cols[0] + 10, rows[0] + 30), "Criterion", fontsize=10)
    page.insert_text((cols[1] + 10, rows[0] + 30), "Weight", fontsize=10)
    page.insert_text((cols[0] + 10, rows[1] + 30), "Experience", fontsize=10)
    page.insert_text((cols[1] + 10, rows[1] + 30), "40", fontsize=10)
    page.insert_text((cols[0] + 10, rows[2] + 30), "Capacity", fontsize=10)
    page.insert_text((cols[1] + 10, rows[2] + 30), "30", fontsize=10)

    data = doc.tobytes()
    doc.close()
    return data


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    """Create a ZIP archive from a name->bytes mapping."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _request(**overrides) -> V2ExtractRequest:
    defaults = {"url": "https://docs.tenders-sa.org/docs/test/doc.pdf"}
    defaults.update(overrides)
    return V2ExtractRequest(**defaults)


# =========================================================================
# 1. PDF over 30 pages returns pages 31+ when budget permits
# =========================================================================


def test_pages_beyond_old_30_page_limit_are_returned():
    data = _pdf_bytes_varied(40)
    response = run_extraction(data, "large.pdf", _request())

    assert len(response.pages) == 40
    assert [p.page for p in response.pages] == list(range(1, 41))


# =========================================================================
# 2. Content over 50,000 characters is returned when permitted
# =========================================================================


def test_content_beyond_50000_characters_is_returned():
    long_text = ("word " * 400).strip()
    data = _pdf_bytes(pages=30, text=long_text)
    response = run_extraction(data, "long.pdf", _request())

    total_chars = sum(len(p.text) for p in response.pages)
    assert total_chars > 50000
    assert response.budget.included_character_count == total_chars


# =========================================================================
# 3. Real page numbers remain correct
# =========================================================================


def test_real_page_numbers_are_preserved():
    data = _pdf_bytes_varied(5)
    response = run_extraction(data, "pages.pdf", _request())

    assert [p.page for p in response.pages] == [1, 2, 3, 4, 5]
    assert response.pages[2].page == 3


# =========================================================================
# 4. Pages and blocks in deterministic reading order
# =========================================================================


def test_blocks_are_in_reading_order():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 500), "BOTTOM BLOCK", fontsize=12)
    page.insert_text((72, 96), "TOP BLOCK", fontsize=12)
    data = doc.tobytes()
    doc.close()

    response = run_extraction(data, "order.pdf", _request())
    page_obj = response.pages[0]
    texts = [b.text for b in page_obj.blocks if b.text]
    assert "TOP BLOCK" in texts
    assert "BOTTOM BLOCK" in texts
    top_index = texts.index("TOP BLOCK")
    bottom_index = texts.index("BOTTOM BLOCK")
    assert top_index < bottom_index
    orders = [b.reading_order for b in page_obj.blocks]
    assert orders == sorted(orders)


def test_pages_are_sorted_in_document_order():
    data = _pdf_bytes_varied(6)
    response = run_extraction(data, "sorted.pdf", _request())
    assert [p.page for p in response.pages] == sorted(p.page for p in response.pages)


# =========================================================================
# 5/6. Deterministic hashing
# =========================================================================


def test_identical_content_produces_identical_hashes():
    data_a = _pdf_bytes(pages=2, text="Same content")
    data_b = data_a

    response_a = run_extraction(data_a, "a.pdf", _request())
    response_b = run_extraction(data_b, "b.pdf", _request())

    assert response_a.content_sha256 == response_b.content_sha256
    for page_a, page_b in zip(response_a.pages, response_b.pages):
        assert page_a.content_sha256 == page_b.content_sha256
    member_a = response_a.members[0]
    member_b = response_b.members[0]
    assert member_a.content_sha256 == member_b.content_sha256


def test_different_content_changes_hashes():
    data_a = _pdf_bytes(pages=1, text="Content alpha")
    data_b = _pdf_bytes(pages=1, text="Content beta")

    response_a = run_extraction(data_a, "a.pdf", _request())
    response_b = run_extraction(data_b, "b.pdf", _request())

    assert response_a.content_sha256 != response_b.content_sha256
    assert response_a.pages[0].content_sha256 != response_b.pages[0].content_sha256


def test_document_hash_matches_original_document_bytes():
    data = _pdf_bytes_varied(3)
    response = run_extraction(data, "hash.pdf", _request())

    expected = sha256_bytes(data)
    assert response.content_sha256 == expected
    assert response.pages[0].content_sha256 == sha256_text(response.pages[0].text)


# =========================================================================
# 7. Identity fields always present
# =========================================================================


def test_identity_fields_always_present():
    data = _pdf_bytes(pages=1)
    response = run_extraction(data, "identity.pdf", _request())

    assert response.schema_version == SCHEMA_VERSION
    assert response.extraction_profile == EXTRACTION_PROFILE


# =========================================================================
# 8. Page budget exclusion is truthful
# =========================================================================


def test_page_budget_exclusion_is_truthful():
    data = _pdf_bytes_varied(10)
    response = run_extraction(data, "budget.pdf", _request(max_pages=5))

    assert response.budget.included_page_count == 5
    assert response.budget.excluded_page_count == 5
    assert response.budget.total_pages == 10
    assert response.budget.input_was_truncated is True
    assert MAX_PAGES_EXCEEDED in response.budget.exclusion_reasons
    assert [p.page for p in response.pages] == [1, 2, 3, 4, 5]
    assert response.budget.excluded_page_numbers == [6, 7, 8, 9, 10]


# =========================================================================
# 9. Character budget exclusion is truthful (no partial pages)
# =========================================================================


def test_character_budget_exclusion_does_not_partially_cut_pages():
    data = _pdf_bytes_varied(4)
    # Each page has ~25 chars; allow 2 pages worth, then exclude cleanly.
    response = run_extraction(data, "chars.pdf", _request(max_characters=60))

    assert response.budget.input_was_truncated is True
    assert MAX_CHARACTERS_EXCEEDED in response.budget.exclusion_reasons
    # Every included page is fully present — no partially cut page.
    for page in response.pages:
        assert page.text.strip() != ""
        assert page.text.strip().startswith("Content of page number")
    included_chars = sum(len(p.text) for p in response.pages)
    assert included_chars <= 60
    assert response.budget.included_character_count == included_chars


def test_character_budget_larger_than_single_page_includes_whole_pages():
    data = _pdf_bytes_varied(3)
    response = run_extraction(data, "chars2.pdf", _request(max_characters=1_000_000))
    assert response.budget.included_page_count == 3
    assert response.budget.input_was_truncated is False


# =========================================================================
# 10. Timeout handling
# =========================================================================


def test_budget_tracker_timeout_with_injected_clock():
    clock = {"now": 0.0}

    def now_fn():
        return clock["now"]

    budget = BudgetTracker(max_pages=10, max_characters=10 ** 9, timeout_ms=100, now_fn=now_fn)
    budget.start()
    assert budget.timeout_exceeded() is False

    clock["now"] = 0.2  # past deadline
    assert budget.timeout_exceeded() is True


def test_timeout_reports_truncation_when_some_pages_extracted(monkeypatch):
    import app.v2.service as service_mod

    data = _pdf_bytes_varied(50)
    state = {"checks": 0}

    def now_fn():
        state["checks"] += 1
        # Allow the start call + ~8 page checks before the deadline passes.
        return 0.0 if state["checks"] < 10 else 60.0

    class ClockBudget(BudgetTracker):
        def __post_init__(self):
            super().__post_init__()
            self._clock = now_fn

    monkeypatch.setattr(service_mod, "BudgetTracker", ClockBudget)

    response = run_extraction(data, "timeout.pdf", _request(timeout_ms=1000))

    assert response.budget.input_was_truncated is True
    assert TIMEOUT_EXCEEDED in response.budget.exclusion_reasons
    assert 1 <= len(response.pages) <= 8


# =========================================================================
# 11. Mixed digital/scanned PDF (OCR off)
# =========================================================================


def test_mixed_digital_scanned_pdf_keeps_digital_and_marks_scanned():
    data = _mixed_digital_scanned_pdf()
    response = run_extraction(data, "mixed.pdf", _request(ocr_enabled=False))

    pages = {p.page: p for p in response.pages}
    assert pages[1].scanned is False
    assert pages[1].text.strip() == "Digital page one"

    scanned = pages[2]
    assert scanned.scanned is True
    assert scanned.requires_ocr is True
    assert scanned.text == ""
    assert any("scanned" in w for w in scanned.warnings)

    assert pages[3].scanned is False
    assert pages[3].text.strip() == "Digital page three"


# =========================================================================
# 12. OCR flag is exposed but no OCR is pretended
# =========================================================================


def test_ocr_enabled_does_not_pretend_ocr_occurred():
    data = _mixed_digital_scanned_pdf()
    response = run_extraction(data, "mixed.pdf", _request(ocr_enabled=True))

    scanned = next(p for p in response.pages if p.page == 2)
    assert scanned.requires_ocr is True
    assert scanned.text == ""
    assert any("ocr" in w.lower() for w in scanned.warnings)


# =========================================================================
# 13/14/15. ZIP archive provenance
# =========================================================================


def test_zip_members_retain_filenames_and_page_provenance():
    pdf_a = _pdf_bytes(pages=2, text="Member A content")
    pdf_b = _pdf_bytes(pages=1, text="Member B content")
    data = _zip_bytes({"specification.pdf": pdf_a, "pricing.pdf": pdf_b})

    response = run_extraction(data, "tender-pack.zip", _request())

    assert len(response.members) == 2
    member_a = response.members[0]
    member_b = response.members[1]

    assert member_a.member_file_name == "specification.pdf"
    assert member_a.archive_file_name == "tender-pack.zip"
    assert member_a.status == "extracted"
    assert member_a.mime_type == "application/pdf"
    assert member_a.pages == [1, 2]

    assert member_b.member_file_name == "pricing.pdf"
    assert member_b.pages == [3]  # combined document space

    # Page provenance
    page2 = response.pages[1]
    assert page2.page == 2
    assert page2.source_member_name == "specification.pdf"
    page3 = response.pages[2]
    assert page3.page == 3
    assert page3.source_member_name == "pricing.pdf"

    # Deterministic ordering: archive entry order
    assert [p.page for p in response.pages] == [1, 2, 3]


def test_unsupported_archive_members_reported_skipped():
    pdf = _pdf_bytes(pages=1, text="Spec content")
    data = _zip_bytes({"spec.pdf": pdf, "logo.png": b"\x89PNG\r\n\x1a\n", "notes.txt": b"hello"})

    response = run_extraction(data, "pack.zip", _request())

    statuses = {m.member_file_name: m.status for m in response.members}
    assert statuses["spec.pdf"] == "extracted"
    assert statuses["logo.png"] == "unsupported_format"
    assert statuses["notes.txt"] == "extracted"
    assert len(response.pages) == 2
    assert response.pages[1].source_member_name == "notes.txt"


def test_one_failed_member_does_not_erase_extracted_members():
    good_pdf = _pdf_bytes(pages=1, text="Good member")
    bad_pdf = b"%PDF-1.4 this is not a real pdf"  # corrupt
    data = _zip_bytes({"good.pdf": good_pdf, "broken.pdf": bad_pdf})

    response = run_extraction(data, "pack.zip", _request())

    statuses = {m.member_file_name: m.status for m in response.members}
    assert statuses["good.pdf"] == "extracted"
    assert statuses["broken.pdf"] == "corrupt_member"
    assert len(response.pages) == 1
    assert response.pages[0].text.strip() == "Good member"


# =========================================================================
# 16. Tables preserved
# =========================================================================


def test_tables_rows_columns_spans_cells_coordinates_preserved():
    data = _table_pdf()
    response = run_extraction(data, "table.pdf", _request(include_tables=True))

    page_obj = response.pages[0]
    assert len(page_obj.tables) >= 1
    table = page_obj.tables[0]

    assert table.row_count == 3
    assert table.column_count == 2
    assert table.coordinates is not None
    assert table.coordinates.width > 0
    assert table.coordinates.height > 0

    cell_texts = [(c.row, c.column, c.text) for c in table.cells]
    assert (0, 0, "Criterion") in cell_texts
    assert (1, 0, "Experience") in cell_texts
    assert (1, 1, "40") in cell_texts

    for cell in table.cells:
        assert cell.row_span == 1
        assert cell.column_span == 1
        assert cell.coordinates is not None


def test_tables_disabled_returns_empty_collection():
    data = _table_pdf()
    response = run_extraction(data, "table.pdf", _request(include_tables=False))
    assert response.pages[0].tables == []


# =========================================================================
# 17. Coordinates omitted when unavailable
# =========================================================================


def test_coordinates_omitted_when_disabled():
    data = _table_pdf()
    response = run_extraction(data, "coords.pdf", _request(include_coordinates=False))

    page_obj = response.pages[0]
    assert all(b.coordinates is None for b in page_obj.blocks)
    assert all(t.coordinates is None for t in page_obj.tables)
    for table in page_obj.tables:
        assert all(c.coordinates is None for c in table.cells)


def test_coordinates_present_for_digital_blocks():
    data = _pdf_bytes(pages=1, text="Heading block")
    response = run_extraction(data, "coords2.pdf", _request(include_coordinates=True))
    page_obj = response.pages[0]
    assert any(b.coordinates is not None for b in page_obj.blocks)


# =========================================================================
# 18. Invalid request fields return non-fallback 4xx
# =========================================================================


def test_invalid_request_fields_raise_validation_error():
    with pytest.raises(ValueError):
        _request(max_pages=0)
    with pytest.raises(ValueError):
        _request(max_pages=-5)
    with pytest.raises(ValueError):
        _request(max_characters=0)
    with pytest.raises(ValueError):
        _request(timeout_ms=-1)
    with pytest.raises(ValueError):
        _request(max_pages=10 ** 9)  # above configured upper bound
    with pytest.raises(ValueError):
        V2ExtractRequest(url="")  # missing URL


# =========================================================================
# 19/20. Errors: non-fallback 5xx, empty extraction
# =========================================================================


def test_empty_extraction_raises_error_not_empty_pages():
    with pytest.raises(V2ExtractionError):
        run_extraction(b"", "empty.pdf", _request())


def test_extraction_failure_raises_non_fallback_error():
    # Corrupt PDF bytes that fitz cannot open (no %PDF magic -> "other" path
    # tries registry and fails as unsupported).
    with pytest.raises(V2ExtractionError):
        run_extraction(b"\x00\x01\x02\x03", "garbage.bin", _request())


# =========================================================================
# 21. Archive safety
# =========================================================================


def test_archive_path_traversal_is_rejected():
    good_pdf = _pdf_bytes(pages=1, text="Safe content")
    data = _zip_bytes({"../evil.pdf": good_pdf, "ok.pdf": good_pdf})

    response = run_extraction(data, "pack.zip", _request())

    names = {m.member_file_name for m in response.members}
    statuses = {m.member_file_name: m.status for m in response.members}
    assert "ok.pdf" in names
    assert statuses["ok.pdf"] == "extracted"
    assert "../evil.pdf" in names
    assert statuses["../evil.pdf"] == "unsafe_archive_path"
    assert len(response.pages) == 1


def test_absolute_and_unsafe_member_paths_rejected():
    good_pdf = _pdf_bytes(pages=1, text="Safe content")
    data = _zip_bytes({"/etc/passwd.pdf": good_pdf, "safe.pdf": good_pdf})

    response = run_extraction(data, "pack.zip", _request())

    statuses = {m.member_file_name: m.status for m in response.members}
    assert statuses["safe.pdf"] == "extracted"
    assert statuses["/etc/passwd.pdf"] == "unsafe_archive_path"


def test_archive_bomb_size_limits_are_enforced(monkeypatch):
    import app.v2.service as service_mod

    from app.v2.archive import ArchiveProcessor as RealArchiveProcessor

    class LimitedProcessor(RealArchiveProcessor):
        def __init__(self, data, archive_file_name, budget):
            super().__init__(data, archive_file_name=archive_file_name, budget=budget, max_members=3)

    monkeypatch.setattr(service_mod, "ArchiveProcessor", LimitedProcessor)

    good_pdf = _pdf_bytes(pages=1, text="Safe content")
    data = _zip_bytes({f"m{i}.pdf": good_pdf for i in range(5)})

    with pytest.raises(V2ExtractionError):
        run_extraction(data, "pack.zip", _request())


def test_zip_bomb_ratio_is_rejected(monkeypatch):
    # Highly compressible repeated content over the size limit.
    import app.v2.service as service_mod

    from app.v2.archive import ArchiveProcessor as RealArchiveProcessor

    class SizeLimitedProcessor(RealArchiveProcessor):
        def __init__(self, data, archive_file_name, budget):
            super().__init__(data, archive_file_name=archive_file_name, budget=budget, max_member_size=1000)

    monkeypatch.setattr(service_mod, "ArchiveProcessor", SizeLimitedProcessor)

    big = b"A" * 10000
    data = _zip_bytes({"big.pdf": big})

    with pytest.raises(V2ExtractionError):
        run_extraction(data, "pack.zip", _request())


# =========================================================================
# Endpoint-level tests (via TestClient, no external URLs)
# =========================================================================


def _make_client(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    document_bytes = {}

    async def fake_fetch(url: str) -> bytes:
        return document_bytes.get(url)

    monkeypatch.setattr("app.main._fetch_document_from_url", fake_fetch)
    return TestClient(app), document_bytes


def test_endpoint_returns_200_and_identity_fields(monkeypatch):
    client, docs = _make_client(monkeypatch)
    url = "https://docs.tenders-sa.org/docs/t1/doc.pdf"
    docs[url] = _pdf_bytes(pages=2, text="Endpoint content")

    response = client.post(
        "/v2/extract-layout",
        json={"url": url, "file_name": "doc.pdf"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["schemaVersion"] == 1
    assert body["extractionProfile"] == "v1-pymupdf-layout"
    assert body["sourceFileName"] == "doc.pdf"
    assert body["documentId"]
    assert body["plainText"]
    assert len(body["pages"]) == 2
    assert body["pages"][0]["page"] == 1
    assert body["pages"][1]["page"] == 2


def test_endpoint_invalid_request_returns_400(monkeypatch):
    client, _ = _make_client(monkeypatch)

    response = client.post(
        "/v2/extract-layout",
        json={"url": "https://docs.tenders-sa.org/x.pdf", "max_pages": 0},
    )

    assert response.status_code == 400
    assert response.json()["detail"]


def test_endpoint_missing_url_returns_400(monkeypatch):
    client, _ = _make_client(monkeypatch)

    response = client.post("/v2/extract-layout", json={})
    assert response.status_code == 400


def test_endpoint_empty_document_returns_400(monkeypatch):
    client, docs = _make_client(monkeypatch)
    url = "https://docs.tenders-sa.org/docs/t1/empty.pdf"
    docs[url] = b""

    response = client.post("/v2/extract-layout", json={"url": url})
    assert response.status_code == 400


def test_endpoint_timeout_returns_truncated_200_or_504(monkeypatch):
    client, docs = _make_client(monkeypatch)
    url = "https://docs.tenders-sa.org/docs/t1/big.pdf"
    docs[url] = _pdf_bytes_varied(200)

    response = client.post(
        "/v2/extract-layout",
        json={"url": url, "timeout_ms": 1},
    )

    if response.status_code == 200:
        body = response.json()
        assert body["budget"]["inputWasTruncated"] is True
        assert len(body["pages"]) >= 1
    else:
        assert response.status_code == 504


def test_endpoint_zip_provenance_end_to_end(monkeypatch):
    client, docs = _make_client(monkeypatch)
    url = "https://docs.tenders-sa.org/docs/t1/pack.zip"
    docs[url] = _zip_bytes(
        {"spec.pdf": _pdf_bytes(pages=1, text="Spec content"), "corrupt.pdf": b"%PDF broken"}
    )

    response = client.post(
        "/v2/extract-layout",
        json={"url": url, "file_name": "tender-pack.zip"},
    )

    assert response.status_code == 200
    body = response.json()
    statuses = {m["memberFileName"]: m["status"] for m in body["members"]}
    assert statuses["spec.pdf"] == "extracted"
    assert statuses["corrupt.pdf"] == "corrupt_member"
    assert len(body["pages"]) == 1
    assert body["pages"][0]["sourceMemberName"] == "spec.pdf"


# =========================================================================
# v1 contract regression guard
# =========================================================================


def test_v1_endpoint_still_behaves_as_an_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    url = "https://docs.tenders-sa.org/docs/t1/legacy.pdf"

    async def fake_fetch(_url: str) -> bytes:
        return _pdf_bytes(text="Legacy endpoint content")

    monkeypatch.setattr("app.main._fetch_document_from_url", fake_fetch)
    with TestClient(app) as client:
        response = client.post("/v1/extract", json={"url": url})

    assert response.status_code == 200
    assert "confidence" in response.json()


def test_governed_analysis_layout_route_is_registered(monkeypatch):
    client, docs = _make_client(monkeypatch)
    url = "https://docs.tenders-sa.org/docs/t1/layout.pdf"
    docs[url] = _pdf_bytes(text="Governed layout endpoint content")

    response = client.post(
        "/v1/analysis-layout",
        json={"documentId": "doc-1", "url": url},
    )

    assert response.status_code == 200
    assert response.json()["documentId"] == "doc-1"
