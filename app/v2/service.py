"""V2 layout extraction orchestration.

Additive endpoint logic for ``POST /v2/extract-layout``. Reuses the
existing secure download path (``_fetch_document_from_url``) and the
v1 extractor registry for non-PDF file dispatch; v1 behavior is untouched.

Flow:
1. Request validation and defaults (schemas.V2ExtractRequest).
2. Safe document acquisition (reused URL fetch).
3. File-type dispatch (PDF / ZIP / other supported).
4. Page/block extraction (PyMuPDF), table extraction, scan detection.
5. Archive-member processing (app.v2.archive).
6. Budget accounting (app.v2.budget).
7. Stable hashing (app.v2.hashing).
8. Response serialization (schemas.V2ExtractResponse).
"""

import logging
from typing import Optional

import fitz  # type: ignore[import-not-found]

from .archive import (
    ArchiveProcessor,
    budget_skipped_member_record,
    failed_member_record,
    mime_for_name,
    unsupported_member_record,
)
from .budget import (
    MAX_CHARACTERS_EXCEEDED,
    MAX_PAGES_EXCEEDED,
    TIMEOUT_EXCEEDED,
    BudgetTracker,
)
from .extraction import extract_page
from .hashing import sha256_pages, sha256_text
from .schemas import (
    EXTRACTION_PROFILE,
    SCHEMA_VERSION,
    Budget,
    Member,
    Page,
    V2ExtractRequest,
    V2ExtractResponse,
)

logger = logging.getLogger(__name__)

_PDF_MAGIC = b"%PDF"
_ZIP_MAGIC = b"PK\x03\x04"


class V2ExtractionError(Exception):
    """Raised when extraction cannot produce any page (non-fallback 5xx)."""


def _detect_kind(data: bytes) -> str:
    if data.startswith(_PDF_MAGIC):
        return "pdf"
    if data.startswith(_ZIP_MAGIC):
        return "zip"
    return "other"


def _run_budget_checks(budget: BudgetTracker) -> Optional[str]:
    """Return an exclusion reason when budgets/clock force a stop, else None."""
    if budget.timeout_exceeded():
        return TIMEOUT_EXCEEDED
    if not budget.pages_remaining():
        return MAX_PAGES_EXCEEDED
    return None


def _process_pdf(
    data: bytes,
    member_name: str,
    archive_file_name: Optional[str],
    budget: BudgetTracker,
    include_tables: bool,
    include_coordinates: bool,
    ocr_enabled: bool,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
    doc_page_offset: int,
) -> tuple[list[Page], int, Member, int]:
    """Extract one PDF (single file or archive member) into combined document space.

    Returns (pages, doc_page_offset, member, next_doc_page_offset).
    """
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        member = failed_member_record(member_name, archive_file_name, "application/pdf", f"pdf_open_failed: {exc}")
        budget.record_member_excluded("member_failed")
        warnings.append(f"member_failed: {member_name}")
        members.append(member)
        return pages, doc_page_offset, member, doc_page_offset

    try:
        total_pages = len(doc)
        member_pages: list[int] = []
        block_count = 0
        member_page_texts: list[str] = []
        early_stop_reason: Optional[str] = None
        stopped_at_source_index: Optional[int] = None

        for source_index in range(total_pages):
            doc_page_number = doc_page_offset + source_index + 1
            budget.register_page_seen()

            if budget.timeout_exceeded():
                budget.register_page_excluded(doc_page_number, TIMEOUT_EXCEEDED)
                budget.record_member_excluded(TIMEOUT_EXCEEDED)
                warnings.append("timeout_exceeded_mid_extraction")
                early_stop_reason = TIMEOUT_EXCEEDED
                stopped_at_source_index = source_index
                break
            if not budget.pages_remaining():
                budget.register_page_excluded(doc_page_number, MAX_PAGES_EXCEEDED)
                budget.record_member_excluded(MAX_PAGES_EXCEEDED)
                early_stop_reason = MAX_PAGES_EXCEEDED
                stopped_at_source_index = source_index
                break

            page_obj = extract_page(
                doc[source_index],
                page_number=doc_page_number,
                include_tables=include_tables,
                include_coordinates=include_coordinates,
                ocr_enabled=ocr_enabled,
            )

            char_count = len(page_obj.text)

            if not budget.can_include_page(char_count):
                budget.register_page_excluded(doc_page_number, MAX_CHARACTERS_EXCEEDED)
                budget.record_member_excluded(MAX_CHARACTERS_EXCEEDED)
                warnings.append("max_characters_exceeded_page_excluded")
                continue

            page_obj.source_file_name = archive_file_name or member_name
            page_obj.source_member_name = member_name if archive_file_name else None

            budget.register_page_included(char_count)
            pages.append(page_obj)
            member_pages.append(doc_page_number)
            block_count += len(page_obj.blocks)
            member_page_texts.append(page_obj.text)

        # Pages after an early stop are known (len(doc)) — register them so
        # the budget accounting is truthful without extra extraction work.
        if early_stop_reason is not None and stopped_at_source_index is not None:
            for source_index in range(stopped_at_source_index + 1, total_pages):
                doc_page_number = doc_page_offset + source_index + 1
                budget.register_page_seen()
                budget.register_page_excluded(doc_page_number, early_stop_reason)

        member = Member(
            archive_file_name=archive_file_name,
            member_file_name=member_name,
            mime_type="application/pdf",
            content_sha256=sha256_pages(member_page_texts) if member_page_texts else sha256_text(""),
            status="extracted",
            pages=member_pages,
            block_count=block_count,
            warnings=[],
        )
        members.append(member)
        return pages, doc_page_offset, member, doc_page_offset + total_pages

    finally:
        try:
            doc.close()
        except Exception:
            pass


def _extract_single_document(
    data: bytes,
    kind: str,
    file_name: Optional[str],
    request: V2ExtractRequest,
    budget: BudgetTracker,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
) -> None:
    """Extract a single non-archive file (PDF or other supported format)."""
    if kind == "pdf":
        _process_pdf(
            data,
            member_name=file_name or "document.pdf",
            archive_file_name=None,
            budget=budget,
            include_tables=request.include_tables,
            include_coordinates=request.include_coordinates,
            ocr_enabled=request.ocr_enabled,
            pages=pages,
            members=members,
            warnings=warnings,
            doc_page_offset=0,
        )
        return

    # Non-PDF single file: dispatch through the existing v1 registry and
    # emit a single synthetic page (no real page numbers exist for these).
    from ..extractors import ExtractorRegistry  # lazy: avoids import cycles

    extractor = ExtractorRegistry.get_extractor(data, filename=file_name)
    if extractor is None:
        raise V2ExtractionError("Unsupported document type")

    try:
        result = extractor.extract(data, filename=file_name)
    except Exception as exc:
        logger.warning("v2_non_pdf_extraction_failed", extra={"member": file_name, "error": str(exc)})
        raise V2ExtractionError(f"Extraction failed: {exc}") from exc

    full_text = (result.full_text or "").strip()
    char_count = len(full_text)

    budget.register_page_seen()
    if not budget.can_include_page(char_count):
        budget.register_page_excluded(1, MAX_CHARACTERS_EXCEEDED)
        warnings.append("max_characters_exceeded_page_excluded")
        return

    page_obj = Page(
        page=1,
        text=full_text,
        markdown=full_text,
        content_sha256=sha256_text(full_text),
        extraction_method="digital",
        extraction_confidence=result.confidence or 0.9,
        scanned=False,
        requires_ocr=False,
        source_file_name=file_name,
        source_member_name=None,
        warnings=["layout_unavailable_for_format"] if kind != "pdf" else [],
        blocks=[],
        tables=[],
    )
    budget.register_page_included(char_count)
    pages.append(page_obj)

    members.append(
        Member(
            archive_file_name=None,
            member_file_name=file_name or "document",
            mime_type=mime_for_name(file_name or "") if file_name else None,
            content_sha256=sha256_text(full_text),
            status="extracted",
            pages=[1],
            block_count=0,
            warnings=[],
        )
    )


def _extract_archive(
    data: bytes,
    file_name: Optional[str],
    request: V2ExtractRequest,
    budget: BudgetTracker,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
) -> None:
    """Extract a ZIP archive member-by-member with provenance."""
    archive_file_name = file_name or "archive.zip"

    try:
        processor = ArchiveProcessor(data, archive_file_name=archive_file_name, budget=budget)
    except ValueError as exc:
        raise V2ExtractionError(str(exc)) from exc

    try:
        if not processor.is_within_limits():
            budget.record_member_excluded("archive_exceeds_limits")
            warnings.append("archive_exceeds_limits")
            members.append(
                unsupported_member_record("__archive__", archive_file_name, "archive_exceeds_limits")
            )
            return

        doc_page_offset = 0
        for member_name, member_bytes, supported in processor.iter_members():
            if not supported:
                reason = "unsafe_archive_path" if member_bytes is None and member_name else "unsupported_member"
                budget.record_member_excluded("member_unsupported")
                warnings.append(f"member_skipped_unsupported: {member_name}")
                members.append(unsupported_member_record(member_name, archive_file_name, reason))
                continue

            if budget.timeout_exceeded():
                budget.record_member_excluded(TIMEOUT_EXCEEDED)
                warnings.append("timeout_exceeded_mid_archive")
                members.append(
                    budget_skipped_member_record(member_name, archive_file_name, "skipped_budget_timeout")
                )
                break
            if not budget.pages_remaining():
                budget.record_member_excluded(MAX_PAGES_EXCEEDED)
                warnings.append("max_pages_exceeded_mid_archive")
                members.append(
                    budget_skipped_member_record(member_name, archive_file_name, "skipped_budget_max_pages")
                )
                break

            kind = _detect_kind(member_bytes)
            if kind == "pdf":
                _, doc_page_offset, _member, doc_page_offset = _process_pdf(
                    member_bytes,
                    member_name=member_name,
                    archive_file_name=archive_file_name,
                    budget=budget,
                    include_tables=request.include_tables,
                    include_coordinates=request.include_coordinates,
                    ocr_enabled=request.ocr_enabled,
                    pages=pages,
                    members=members,
                    warnings=warnings,
                    doc_page_offset=doc_page_offset,
                )
            elif kind == "zip":
                budget.record_member_excluded("member_unsupported")
                warnings.append(f"nested_archive_skipped: {member_name}")
                members.append(
                    unsupported_member_record(member_name, archive_file_name, "nested_archive_unsupported")
                )
            else:
                doc_page_offset = _process_non_pdf_member(
                    member_bytes,
                    member_name=member_name,
                    archive_file_name=archive_file_name,
                    request=request,
                    budget=budget,
                    pages=pages,
                    members=members,
                    warnings=warnings,
                    doc_page_offset=doc_page_offset,
                )
    finally:
        processor.close()


def _process_non_pdf_member(
    data: bytes,
    member_name: str,
    archive_file_name: Optional[str],
    request: V2ExtractRequest,
    budget: BudgetTracker,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
    doc_page_offset: int,
) -> int:
    """Extract a non-PDF archive member via the v1 registry (one synthetic page)."""
    from ..extractors import ExtractorRegistry  # lazy: avoids import cycles

    extractor = ExtractorRegistry.get_extractor(data, filename=member_name)
    if extractor is None:
        budget.record_member_excluded("member_unsupported")
        warnings.append(f"member_unsupported: {member_name}")
        members.append(
            unsupported_member_record(member_name, archive_file_name, "member_unsupported_format")
        )
        return doc_page_offset

    doc_page_number = doc_page_offset + 1

    try:
        result = extractor.extract(data, filename=member_name)
    except Exception as exc:
        budget.record_member_excluded("member_failed")
        warnings.append(f"member_failed: {member_name}")
        members.append(
            failed_member_record(member_name, archive_file_name, mime_for_name(member_name), f"extraction_failed: {exc}")
        )
        return doc_page_offset

    full_text = (result.full_text or "").strip()
    char_count = len(full_text)

    budget.register_page_seen()
    if not budget.can_include_page(char_count):
        budget.register_page_excluded(doc_page_number, MAX_CHARACTERS_EXCEEDED)
        budget.record_member_excluded(MAX_CHARACTERS_EXCEEDED)
        warnings.append(f"member_skipped_budget: {member_name}")
        members.append(
            budget_skipped_member_record(member_name, archive_file_name, "skipped_budget_max_characters")
        )
        return doc_page_offset

    page_obj = Page(
        page=doc_page_number,
        text=full_text,
        markdown=full_text,
        content_sha256=sha256_text(full_text),
        extraction_method="digital",
        extraction_confidence=result.confidence or 0.9,
        scanned=False,
        requires_ocr=False,
        source_file_name=archive_file_name,
        source_member_name=member_name,
        warnings=["layout_unavailable_for_format"],
        blocks=[],
        tables=[],
    )
    budget.register_page_included(char_count)
    pages.append(page_obj)

    members.append(
        Member(
            archive_file_name=archive_file_name,
            member_file_name=member_name,
            mime_type=mime_for_name(member_name),
            content_sha256=sha256_text(full_text),
            status="extracted",
            pages=[doc_page_number],
            block_count=0,
            warnings=[],
        )
    )
    return doc_page_offset + 1


def run_extraction(
    data: bytes,
    file_name: Optional[str],
    request: V2ExtractRequest,
) -> V2ExtractResponse:
    """Run the full v2 layout extraction pipeline."""
    max_pages, max_characters, timeout_ms = request.resolved_budgets()
    budget = BudgetTracker(max_pages=max_pages, max_characters=max_characters, timeout_ms=timeout_ms)
    budget.start()

    pages: list[Page] = []
    members: list[Member] = []
    warnings: list[str] = []

    kind = _detect_kind(data)

    if kind == "zip":
        _extract_archive(
            data, file_name, request, budget, pages, members, warnings,
        )
    else:
        _extract_single_document(
            data, kind, file_name, request, budget, pages, members, warnings,
        )

    if not pages:
        if TIMEOUT_EXCEEDED in budget.exclusion_reasons:
            raise V2ExtractionError("Extraction timed out before any page could be produced")
        raise V2ExtractionError("No extractable pages could be produced")

    included_texts = [page.text for page in pages]
    document_hash = sha256_pages(included_texts)

    budget_obj = Budget(
        configured_max_pages=max_pages,
        configured_max_characters=max_characters,
        configured_timeout_ms=timeout_ms,
        total_pages=budget.total_pages_seen,
        included_page_count=budget.included_pages,
        excluded_page_count=budget.total_pages_seen - budget.included_pages,
        excluded_page_numbers=sorted(budget.excluded_page_numbers),
        exclusion_reasons=budget.exclusion_reasons,
        included_character_count=budget.included_characters,
        input_was_truncated=budget.input_was_truncated,
    )

    return V2ExtractResponse(
        schema_version=SCHEMA_VERSION,
        content_sha256=document_hash,
        extraction_profile=EXTRACTION_PROFILE,
        source_file_name=file_name,
        warnings=warnings,
        budget=budget_obj,
        members=members,
        pages=pages,
    )
