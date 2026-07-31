"""V2 layout extraction — Pydantic request/response models.

Additive models for ``POST /v2/extract-layout``. The v1 models in
``app/schemas.py`` are untouched.
"""

import os
from typing import Optional

from pydantic import BaseModel, Field, field_validator


def _positive_int_upper(env_name: str, default: int) -> int:
    try:
        value = int(os.getenv(env_name, str(default)))
    except (TypeError, ValueError):
        value = default
    return value if value > 0 else default


# Defaults (safe service defaults, not echoes of the request)
DEFAULT_MAX_PAGES: int = 200
DEFAULT_MAX_CHARACTERS: int = 500000
DEFAULT_TIMEOUT_MS: int = 300000

# Configured upper bounds (environment-overridable)
UPPER_MAX_PAGES: int = _positive_int_upper("V2_MAX_PAGES_LIMIT", 500)
UPPER_MAX_CHARACTERS: int = _positive_int_upper("V2_MAX_CHARACTERS_LIMIT", 2000000)
UPPER_TIMEOUT_MS: int = _positive_int_upper("V2_TIMEOUT_MS_LIMIT", 600000)

# Stable extraction profile. Change this string whenever extraction behavior
# changes in a cache-invalidating way.
EXTRACTION_PROFILE: str = "v2-layout-pymupdf"
SCHEMA_VERSION: int = 2

# Separator used for deterministic concatenation before hashing.
TEXT_SEPARATOR: str = "\n\n"


class V2ExtractRequest(BaseModel):
    """Request body for ``POST /v2/extract-layout``."""

    url: str = Field(..., min_length=1, description="URL of the document to extract")
    file_name: Optional[str] = Field(
        default=None, description="Optional original filename for provenance"
    )
    max_pages: Optional[int] = Field(
        default=None, description="Positive integer page budget (service default when omitted)"
    )
    max_characters: Optional[int] = Field(
        default=None, description="Positive integer character budget across included pages"
    )
    timeout_ms: Optional[int] = Field(
        default=None, description="Positive integer wall-clock budget in milliseconds"
    )
    ocr_enabled: Optional[bool] = Field(
        default=False, description="Request OCR recovery for scanned pages (unavailable without an approved OCR implementation)"
    )
    include_tables: Optional[bool] = Field(
        default=True, description="Extract tables as structured table objects"
    )
    include_coordinates: Optional[bool] = Field(
        default=True, description="Include best-effort bounding box coordinates"
    )

    @field_validator("max_pages")
    @classmethod
    def _validate_max_pages(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < 1 or value > UPPER_MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {UPPER_MAX_PAGES}")
        return value

    @field_validator("max_characters")
    @classmethod
    def _validate_max_characters(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < 1 or value > UPPER_MAX_CHARACTERS:
            raise ValueError(f"max_characters must be between 1 and {UPPER_MAX_CHARACTERS}")
        return value

    @field_validator("timeout_ms")
    @classmethod
    def _validate_timeout_ms(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < 1 or value > UPPER_TIMEOUT_MS:
            raise ValueError(f"timeout_ms must be between 1 and {UPPER_TIMEOUT_MS}")
        return value

    def resolved_budgets(self) -> tuple[int, int, int]:
        """Return (max_pages, max_characters, timeout_ms) with defaults applied."""
        return (
            self.max_pages if self.max_pages is not None else DEFAULT_MAX_PAGES,
            self.max_characters if self.max_characters is not None else DEFAULT_MAX_CHARACTERS,
            self.timeout_ms if self.timeout_ms is not None else DEFAULT_TIMEOUT_MS,
        )


class Coordinates(BaseModel):
    """Best-effort bounding box in PDF points (top-left origin)."""

    x: float
    y: float
    width: float
    height: float


class Block(BaseModel):
    """A single layout block on a page."""

    id: str
    kind: str  # heading | paragraph | list | table | image | other
    text: str
    reading_order: int
    coordinates: Optional[Coordinates] = None


class Cell(BaseModel):
    """A single table cell."""

    row: int
    column: int
    row_span: int = 1
    column_span: int = 1
    text: str
    coordinates: Optional[Coordinates] = None


class Table(BaseModel):
    """A structured table on a page."""

    id: str
    row_count: int
    column_count: int
    coordinates: Optional[Coordinates] = None
    cells: list[Cell] = Field(default_factory=list)


class Page(BaseModel):
    """A single page in document space (1-based real source page number)."""

    page: int
    text: str
    markdown: str
    content_sha256: str
    extraction_method: str  # digital | ocr | docling
    extraction_confidence: float
    scanned: bool
    requires_ocr: bool
    source_file_name: Optional[str] = None
    source_member_name: Optional[str] = None
    warnings: list[str] = Field(default_factory=list)
    blocks: list[Block] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)


class Member(BaseModel):
    """Provenance record for one archive member (or the sole single file)."""

    archive_file_name: Optional[str] = None
    member_file_name: str
    mime_type: Optional[str] = None
    content_sha256: str
    status: str  # extracted | skipped_unsupported | skipped_budget | failed
    pages: list[int] = Field(default_factory=list)
    block_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class Budget(BaseModel):
    """Truthful budget accounting for the request."""

    configured_max_pages: int
    configured_max_characters: int
    configured_timeout_ms: int
    total_pages: int = 0
    included_page_count: int = 0
    excluded_page_count: int = 0
    excluded_page_numbers: list[int] = Field(default_factory=list)
    exclusion_reasons: list[str] = Field(default_factory=list)
    included_character_count: int = 0
    input_was_truncated: bool = False


class V2ExtractResponse(BaseModel):
    """Response body for ``POST /v2/extract-layout``."""

    schema_version: int = SCHEMA_VERSION
    content_sha256: str
    extraction_profile: str = EXTRACTION_PROFILE
    source_file_name: Optional[str] = None
    warnings: list[str] = Field(default_factory=list)
    budget: Budget
    members: list[Member] = Field(default_factory=list)
    pages: list[Page]
