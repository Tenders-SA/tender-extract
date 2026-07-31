"""FastAPI router for the additive v2 layout extraction endpoint.

``POST /v2/extract-layout`` is additive: the v1 endpoints in ``app/main.py``
are untouched. Document acquisition reuses the existing secure download
path from ``app.main`` (imported lazily to avoid import cycles).
"""

import logging

from fastapi import APIRouter, HTTPException, Request

from .schemas import V2ExtractRequest, V2ExtractResponse
from .service import V2ExtractionError, run_extraction

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Extraction v2"])


@router.post(
    "/v2/extract-layout",
    response_model=V2ExtractResponse,
    responses={
        422: {"description": "Invalid request or unsupported/undownloadable document"},
        415: {"description": "Unsupported document type"},
        500: {"description": "Extraction failure (no v1 fallback)"},
        504: {"description": "Download or extraction timeout"},
    },
)
async def extract_layout(request: Request, payload: V2ExtractRequest) -> V2ExtractResponse:
    """Extract a page-aware document layout for vector indexing.

    Returns real page numbers, reading order, blocks, tables, scanned-page
    state, coordinates, and ZIP archive-member provenance. Budgets
    (pages / characters / wall-clock) are enforced during extraction and
    reported truthfully.
    """
    from ..main import _fetch_document_from_url  # lazy: avoids circular import

    try:
        document_bytes = await _fetch_document_from_url(payload.url)
    except HTTPException:
        raise

    source_file_name = payload.file_name
    if not source_file_name:
        from urllib.parse import unquote, urlparse

        parsed = urlparse(payload.url)
        derived = __import__("os").path.basename(unquote(parsed.path)) or None
        source_file_name = derived

    try:
        return run_extraction(document_bytes, source_file_name, payload)
    except V2ExtractionError as exc:
        logger.warning("v2_extract_layout_failed", extra={"error": str(exc)})
        if "timed out" in str(exc):
            raise HTTPException(status_code=504, detail="Extraction timed out") from exc
        raise HTTPException(status_code=500, detail="Extraction failed") from exc
    except Exception as exc:
        logger.error("v2_extract_layout_unexpected", exc_info=True, extra={"error": str(exc)})
        raise HTTPException(status_code=500, detail="Extraction failed") from exc
