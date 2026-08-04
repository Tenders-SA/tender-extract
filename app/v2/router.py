"""Governed analysis-layout API with bounded blocking extraction."""

import asyncio
import logging
import os
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from .schemas import DEFAULT_TIMEOUT_MS, V2ExtractRequest, V2ExtractResponse
from .service import ExtractionTimeoutError, V2ExtractionError, run_extraction

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Analysis layout extraction"])

MAX_CONCURRENT_EXTRACTIONS = max(1, int(os.getenv("ANALYSIS_LAYOUT_MAX_CONCURRENCY", "2")))
APPLICATION_TIMEOUT_MS = min(
    DEFAULT_TIMEOUT_MS,
    110000,
)
_executor = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_EXTRACTIONS,
    thread_name_prefix="analysis-layout",
)
_loop_limiters: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _error_detail(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _limiter_for_running_loop() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    limiter = _loop_limiters.get(loop)
    if limiter is None:
        limiter = asyncio.Semaphore(MAX_CONCURRENT_EXTRACTIONS)
        _loop_limiters[loop] = limiter
    return limiter


async def _run_bounded_extraction(
    document_bytes: bytes,
    source_file_name: str | None,
    payload: V2ExtractRequest,
) -> V2ExtractResponse:
    timeout_seconds = min(payload.resolved_budgets()[2], APPLICATION_TIMEOUT_MS) / 1000.0
    limiter = _limiter_for_running_loop()
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        await asyncio.wait_for(limiter.acquire(), timeout=timeout_seconds)
    except TimeoutError as exc:
        raise ExtractionTimeoutError("Extraction capacity wait timed out") from exc

    remaining_seconds = timeout_seconds - (loop.time() - started_at)
    if remaining_seconds <= 0:
        limiter.release()
        raise ExtractionTimeoutError("Extraction capacity wait consumed the deadline")

    # The cooperative worker budget is derived from the single application
    # deadline and leaves headroom to serialize safe partial output.
    worker_payload = payload.model_copy(
        update={"timeout_ms": max(1, int(remaining_seconds * 900))}
    )
    future = loop.run_in_executor(
        _executor,
        run_extraction,
        document_bytes,
        source_file_name,
        worker_payload,
    )

    def release_slot(_future: asyncio.Future) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(limiter.release)

    future.add_done_callback(release_slot)
    try:
        # Shield keeps timed-out work bounded by the held capacity slot until
        # the cooperative extraction budget lets the worker finish.
        return await asyncio.wait_for(asyncio.shield(future), timeout=remaining_seconds)
    except TimeoutError as exc:
        raise ExtractionTimeoutError("Application extraction timeout exceeded") from exc


# Spec: layout-extraction-contract §5 — `response_model_exclude_none=True`.
#
# Pydantic serializes an unset `Optional[...]` as JSON `null`, but the TypeScript
# consumer validates with zod, whose `.optional()` accepts `undefined` and
# rejects `null`. Every single-file (non-archive) document sets
# `source_member_name` and `archive_file_name` to None, so the consumer's parse
# failed for plain PDFs while ZIP archives — where both carry real strings —
# parsed cleanly.
#
# Omitting the key instead of emitting null is what "optional" already means to
# the consumer, so this can only turn a parse failure into a success. Applied to
# both routes because they are one handler.
@router.post(
    "/v2/extract-layout",
    response_model=V2ExtractResponse,
    response_model_by_alias=True,
    response_model_exclude_none=True,
    include_in_schema=False,
)
@router.post(
    "/v1/analysis-layout",
    response_model=V2ExtractResponse,
    response_model_by_alias=True,
    response_model_exclude_none=True,
    responses={
        400: {"description": "Invalid request"},
        415: {"description": "Unsupported media type"},
        422: {"description": "Unsafe or invalid document structure"},
        502: {"description": "Remote document unavailable"},
        504: {"description": "Extraction timeout"},
    },
)
async def extract_layout(request: Request, payload: dict[str, Any]) -> V2ExtractResponse:
    """Fetch and extract a document without blocking the async event loop."""
    try:
        validated = V2ExtractRequest.model_validate(payload)
    except ValidationError as exc:
        logger.info(
            "analysis_layout_invalid_request",
            extra={"validation_error_count": len(exc.errors())},
        )
        raise HTTPException(
            status_code=400,
            detail=_error_detail("invalid_request", "Invalid extraction request"),
        ) from exc

    from ..main import _fetch_document_from_url

    try:
        document_bytes = await _fetch_document_from_url(validated.url)
    except HTTPException as exc:
        if exc.status_code == 504:
            code, status = "remote_fetch_timeout", 504
        elif isinstance(exc.detail, str) and exc.detail.startswith("Failed to fetch URL"):
            code, status = "remote_document_unavailable", 502
        else:
            code, status = "invalid_remote_document", exc.status_code
        raise HTTPException(
            status_code=status,
            detail=_error_detail(code, "Remote document could not be fetched"),
        ) from exc

    source_file_name = validated.file_name
    if not source_file_name:
        from urllib.parse import unquote, urlparse

        parsed = urlparse(validated.url)
        source_file_name = os.path.basename(unquote(parsed.path)) or None

    try:
        response = await _run_bounded_extraction(
            document_bytes,
            source_file_name,
            validated,
        )
        return V2ExtractResponse.model_validate(response.model_dump(by_alias=True))
    except V2ExtractionError as exc:
        logger.warning(
            "analysis_layout_failed",
            extra={
                "error_code": exc.error_code,
                "error_type": type(exc).__name__,
                "document_id": validated.document_id,
            },
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=_error_detail(exc.error_code, exc.client_message),
        ) from exc
    except Exception as exc:
        logger.exception(
            "analysis_layout_unexpected",
            extra={
                "error_type": type(exc).__name__,
                "document_id": validated.document_id,
            },
        )
        raise HTTPException(
            status_code=500,
            detail=_error_detail("internal_error", "Extraction failed"),
        ) from exc
