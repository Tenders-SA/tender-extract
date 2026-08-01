"""Analysis-layout extraction orchestration.

The service preserves the legacy ``/v1/extract`` implementation and owns the
new governed layout contract. Document identity always hashes original bytes;
page hashes are separate deterministic layout hashes.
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
from .hashing import sha256_bytes, sha256_text
from .schemas import (
    EXTRACTION_PROFILE,
    SCHEMA_VERSION,
    TEXT_SEPARATOR,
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
    """Typed extraction error mapped by the HTTP router."""

    status_code = 500
    error_code = "extraction_failed"
    client_message = "Extraction failed"


class InvalidRequestError(V2ExtractionError):
    status_code = 400
    error_code = "invalid_request"
    client_message = "Invalid extraction request"


class UnsupportedMediaTypeError(V2ExtractionError):
    status_code = 415
    error_code = "unsupported_media_type"
    client_message = "Unsupported document type"


class UnsafeDocumentError(V2ExtractionError):
    status_code = 422
    error_code = "unsafe_document_structure"
    client_message = "Unsafe or invalid document structure"


class ExtractionTimeoutError(V2ExtractionError):
    status_code = 504
    error_code = "extraction_timeout"
    client_message = "Extraction timed out"


class InternalExtractionError(V2ExtractionError):
    pass


def _detect_kind(data: bytes) -> str:
    if data.startswith(_PDF_MAGIC):
        return "pdf"
    if data.startswith(_ZIP_MAGIC):
        return "zip"
    return "other"


def _run_budget_checks(budget: BudgetTracker) -> Optional[str]:
    if budget.timeout_exceeded():
        return TIMEOUT_EXCEEDED
    if not budget.pages_remaining():
        return MAX_PAGES_EXCEEDED
    if budget.included_characters >= budget.max_characters:
        return MAX_CHARACTERS_EXCEEDED
    return None


def _append_warning(warnings: list[str], warning: str) -> None:
    if warning not in warnings:
        warnings.append(warning)


def _known_pdf_page_count(data: bytes) -> Optional[int]:
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        return None
    try:
        if doc.needs_pass:
            return None
        return len(doc)
    finally:
        doc.close()


def _record_known_excluded_pages(
    budget: BudgetTracker,
    *,
    count: int,
    offset: int,
    reason: str,
) -> None:
    for source_index in range(count):
        page_number = offset + source_index + 1
        budget.register_page_seen()
        budget.register_page_excluded(page_number, reason)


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
) -> tuple[int, Member]:
    """Extract one PDF and return its next combined-document page offset."""
    member_hash = sha256_bytes(data)
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        if archive_file_name is None:
            raise UnsafeDocumentError("Invalid PDF structure") from exc
        member = failed_member_record(
            member_name,
            archive_file_name,
            "application/pdf",
            "pdf_open_failed",
            status="corrupt_member",
            content_sha256=member_hash,
        )
        members.append(member)
        budget.record_member_excluded("corrupt_member")
        _append_warning(warnings, f"corrupt_member:{member_name}")
        return doc_page_offset, member

    try:
        if doc.needs_pass:
            if archive_file_name is None:
                raise UnsafeDocumentError("Encrypted PDF cannot be extracted")
            member = failed_member_record(
                member_name,
                archive_file_name,
                "application/pdf",
                "encrypted_pdf",
                status="encrypted_member",
                content_sha256=member_hash,
            )
            members.append(member)
            budget.record_member_excluded("encrypted_member")
            _append_warning(warnings, f"encrypted_member:{member_name}")
            return doc_page_offset, member

        total_pages = len(doc)
        member_pages: list[int] = []
        member_warnings: list[str] = []
        block_count = 0
        early_stop_reason: Optional[str] = None
        stopped_at_source_index: Optional[int] = None

        for source_index in range(total_pages):
            page_number = doc_page_offset + source_index + 1
            budget.register_page_seen()
            stop_reason = _run_budget_checks(budget)
            if stop_reason is not None:
                budget.register_page_excluded(page_number, stop_reason)
                budget.record_member_excluded(stop_reason)
                early_stop_reason = stop_reason
                stopped_at_source_index = source_index
                break

            try:
                page_obj = extract_page(
                    doc[source_index],
                    page_number=page_number,
                    include_tables=include_tables,
                    include_coordinates=include_coordinates,
                    ocr_enabled=ocr_enabled,
                )
            except Exception as exc:
                reason = f"page_extraction_failed:p{page_number}:{type(exc).__name__}"
                budget.register_page_excluded(page_number, "page_extraction_failed")
                budget.record_member_excluded("page_extraction_failed")
                member_warnings.append(reason)
                _append_warning(warnings, reason)
                continue

            character_count = len(page_obj.text)
            if not budget.can_include_page(character_count):
                budget.register_page_excluded(page_number, MAX_CHARACTERS_EXCEEDED)
                budget.record_member_excluded(MAX_CHARACTERS_EXCEEDED)
                member_warnings.append(f"page_skipped_budget:p{page_number}")
                continue

            page_obj.source_file_name = archive_file_name or member_name
            page_obj.source_member_name = member_name if archive_file_name else None
            budget.register_page_included(character_count)
            pages.append(page_obj)
            member_pages.append(page_number)
            block_count += len(page_obj.blocks)
            member_warnings.extend(page_obj.warnings)

        if early_stop_reason is not None and stopped_at_source_index is not None:
            remaining = total_pages - stopped_at_source_index - 1
            _record_known_excluded_pages(
                budget,
                count=remaining,
                offset=doc_page_offset + stopped_at_source_index + 1,
                reason=early_stop_reason,
            )

        member = Member(
            archive_file_name=archive_file_name,
            member_file_name=member_name,
            mime_type="application/pdf",
            content_sha256=member_hash,
            status="extracted" if member_pages else "skipped_budget",
            pages=member_pages,
            known_page_count=total_pages,
            block_count=block_count,
            warnings=list(dict.fromkeys(member_warnings)),
        )
        members.append(member)
        return doc_page_offset + total_pages, member
    finally:
        doc.close()


def _process_non_pdf_member(
    data: bytes,
    member_name: str,
    archive_file_name: Optional[str],
    budget: BudgetTracker,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
    doc_page_offset: int,
) -> tuple[int, Member]:
    from ..extractors import ExtractorRegistry

    member_hash = sha256_bytes(data)
    extractor = ExtractorRegistry.get_extractor(data, filename=member_name)
    if extractor is None:
        member = unsupported_member_record(
            member_name,
            archive_file_name,
            "unsupported_format",
            status="unsupported_format",
        )
        member.content_sha256 = member_hash
        members.append(member)
        budget.record_member_excluded("unsupported_format")
        return doc_page_offset, member

    try:
        result = extractor.extract(data, filename=member_name)
    except Exception as exc:
        logger.warning(
            "analysis_layout_member_failed",
            extra={"member": member_name, "error_type": type(exc).__name__},
        )
        member = failed_member_record(
            member_name,
            archive_file_name,
            mime_for_name(member_name),
            "member_extraction_failed",
            content_sha256=member_hash,
        )
        members.append(member)
        budget.record_member_excluded("extraction_failed")
        _append_warning(warnings, f"extraction_failed:{member_name}")
        return doc_page_offset, member

    full_text = (result.full_text or "").strip()
    page_number = doc_page_offset + 1
    budget.register_page_seen()
    if not budget.can_include_page(len(full_text)):
        budget.register_page_excluded(page_number, MAX_CHARACTERS_EXCEEDED)
        budget.record_member_excluded(MAX_CHARACTERS_EXCEEDED)
        member = budget_skipped_member_record(
            member_name, archive_file_name, "skipped_budget_max_characters"
        )
        member.content_sha256 = member_hash
        member.known_page_count = 1
        members.append(member)
        return doc_page_offset + 1, member

    page_obj = Page(
        page=page_number,
        text=full_text,
        markdown=full_text,
        content_sha256=sha256_text(full_text),
        extraction_method="digital",
        extraction_confidence=max(0.0, min(1.0, result.confidence or 0.0)),
        is_blank=not bool(full_text),
        scanned=False,
        requires_ocr=False,
        image_coverage=0.0,
        source_file_name=archive_file_name or member_name,
        source_member_name=member_name if archive_file_name else None,
        warnings=["layout_unavailable_for_format"],
        blocks=[],
        tables=[],
    )
    budget.register_page_included(len(full_text))
    pages.append(page_obj)
    member = Member(
        archive_file_name=archive_file_name,
        member_file_name=member_name,
        mime_type=mime_for_name(member_name),
        content_sha256=member_hash,
        status="extracted",
        pages=[page_number],
        known_page_count=1,
        block_count=0,
        warnings=[],
    )
    members.append(member)
    return doc_page_offset + 1, member


def _record_budget_skipped_member(
    data: bytes,
    member_name: str,
    archive_file_name: str,
    budget: BudgetTracker,
    members: list[Member],
    doc_page_offset: int,
    reason: str,
) -> int:
    member = budget_skipped_member_record(member_name, archive_file_name, reason)
    member.content_sha256 = sha256_bytes(data)
    known_pages = _known_pdf_page_count(data) if _detect_kind(data) == "pdf" else None
    member.known_page_count = known_pages
    if known_pages is None:
        budget.register_unknown_pages()
    else:
        _record_known_excluded_pages(
            budget,
            count=known_pages,
            offset=doc_page_offset,
            reason=reason,
        )
        doc_page_offset += known_pages
    budget.record_member_excluded(reason)
    members.append(member)
    return doc_page_offset


def _extract_archive(
    data: bytes,
    file_name: Optional[str],
    request: V2ExtractRequest,
    budget: BudgetTracker,
    pages: list[Page],
    members: list[Member],
    warnings: list[str],
) -> None:
    archive_file_name = file_name or "archive.zip"
    try:
        processor = ArchiveProcessor(data, archive_file_name=archive_file_name, budget=budget)
    except ValueError as exc:
        raise UnsafeDocumentError("Invalid ZIP archive") from exc

    try:
        if not processor.is_within_limits():
            raise UnsafeDocumentError("Archive safety limits exceeded")

        doc_page_offset = 0
        for member_name, member_bytes, entry_status in processor.iter_members():
            if entry_status != "extracted" or member_bytes is None:
                member = unsupported_member_record(
                    member_name,
                    archive_file_name,
                    entry_status,
                    status=entry_status,
                )
                members.append(member)
                budget.register_member(processed=False)
                budget.record_member_excluded(entry_status)
                _append_warning(warnings, f"{entry_status}:{member_name}")
                continue

            stop_reason = _run_budget_checks(budget)
            if stop_reason is not None:
                doc_page_offset = _record_budget_skipped_member(
                    member_bytes,
                    member_name,
                    archive_file_name,
                    budget,
                    members,
                    doc_page_offset,
                    stop_reason,
                )
                budget.register_member(processed=False)
                _append_warning(warnings, f"skipped_budget:{member_name}")
                continue

            kind = _detect_kind(member_bytes)
            if kind == "zip":
                member = unsupported_member_record(
                    member_name,
                    archive_file_name,
                    "nested_archive_unsupported",
                    status="unsupported_format",
                )
                member.content_sha256 = sha256_bytes(member_bytes)
                members.append(member)
                budget.register_member(processed=False)
                budget.record_member_excluded("unsupported_format")
                continue
            if kind == "pdf":
                doc_page_offset, member = _process_pdf(
                    member_bytes,
                    member_name,
                    archive_file_name,
                    budget,
                    request.include_tables,
                    request.include_coordinates,
                    request.ocr_enabled,
                    pages,
                    members,
                    warnings,
                    doc_page_offset,
                )
            else:
                doc_page_offset, member = _process_non_pdf_member(
                    member_bytes,
                    member_name,
                    archive_file_name,
                    budget,
                    pages,
                    members,
                    warnings,
                    doc_page_offset,
                )
            budget.register_member(processed=member.status == "extracted")
    finally:
        processor.close()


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
    member_name = file_name or ("document.pdf" if kind == "pdf" else "document")
    if kind == "pdf":
        _offset, member = _process_pdf(
            data,
            member_name,
            None,
            budget,
            request.include_tables,
            request.include_coordinates,
            request.ocr_enabled,
            pages,
            members,
            warnings,
            0,
        )
    else:
        try:
            _offset, member = _process_non_pdf_member(
                data,
                member_name,
                None,
                budget,
                pages,
                members,
                warnings,
                0,
            )
        except Exception as exc:
            raise InternalExtractionError("Non-PDF extraction failed") from exc
        if member.status == "unsupported_format":
            raise UnsupportedMediaTypeError("Unsupported document type")
    budget.register_member(processed=member.status == "extracted")


def run_extraction(
    data: bytes,
    file_name: Optional[str],
    request: V2ExtractRequest,
) -> V2ExtractResponse:
    """Run the complete governed layout extraction pipeline."""
    if not data:
        raise InvalidRequestError("Document is empty")

    document_hash = sha256_bytes(data)
    max_pages, max_characters, timeout_ms = request.resolved_budgets()
    budget = BudgetTracker(
        max_pages=max_pages,
        max_characters=max_characters,
        timeout_ms=timeout_ms,
    )
    budget.start()

    pages: list[Page] = []
    members: list[Member] = []
    warnings: list[str] = []
    kind = _detect_kind(data)

    if kind == "zip":
        _extract_archive(data, file_name, request, budget, pages, members, warnings)
    else:
        _extract_single_document(
            data, kind, file_name, request, budget, pages, members, warnings
        )

    if not pages:
        if TIMEOUT_EXCEEDED in budget.exclusion_reasons:
            raise ExtractionTimeoutError("No page completed before the timeout")
        statuses = {member.status for member in members}
        if statuses and statuses <= {"unsupported_format"}:
            raise UnsupportedMediaTypeError("No supported archive members")
        if statuses & {"unsafe_archive_path", "corrupt_member", "encrypted_member"}:
            raise UnsafeDocumentError("No usable pages in archive")
        raise InternalExtractionError("No extractable pages could be produced")

    plain_text = TEXT_SEPARATOR.join(page.text for page in pages)
    excluded_page_count = max(0, budget.total_pages_seen - budget.included_pages)
    budget_obj = Budget(
        configured_max_pages=max_pages,
        configured_max_characters=max_characters,
        configured_timeout_ms=timeout_ms,
        total_pages=budget.total_pages_seen,
        processed_pages=budget.included_pages,
        unknown_page_count=budget.unknown_page_count,
        included_page_count=budget.included_pages,
        excluded_page_count=excluded_page_count,
        excluded_page_numbers=sorted(set(budget.excluded_page_numbers)),
        exclusion_reasons=budget.exclusion_reasons,
        included_character_count=budget.included_characters,
        total_members=budget.total_members,
        processed_members=budget.processed_members,
        excluded_members=budget.excluded_members,
        input_was_truncated=budget.input_was_truncated,
    )
    partial = (
        budget.input_was_truncated
        or any(member.status != "extracted" for member in members)
        or any(
            warning.startswith(("table_", "text_parser_failed"))
            for page in pages
            for warning in page.warnings
        )
    )

    return V2ExtractResponse(
        schema_version=SCHEMA_VERSION,
        document_id=request.document_id or document_hash,
        content_sha256=document_hash,
        extraction_profile=EXTRACTION_PROFILE,
        plain_text=plain_text,
        source_file_name=file_name,
        warnings=list(dict.fromkeys(warnings)),
        budget=budget_obj,
        members=members,
        pages=pages,
        partial=partial,
    )
