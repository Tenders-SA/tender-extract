"""Page-aware layout extraction using PyMuPDF.

Produces deterministic page text, layout blocks, tables, and scan state.
Reading order is derived from block geometry (top-to-bottom, left-to-right),
never raw PDF object order.

Coordinates are best-effort: they are omitted when unavailable, never
fabricated.
"""

import re
from typing import Optional

import fitz  # PyMuPDF  # type: ignore[import-not-found]

from .hashing import sha256_text
from .schemas import Block, Cell, Coordinates, Page, Table

# Allowed block kinds
KIND_HEADING = "heading"
KIND_PARAGRAPH = "paragraph"
KIND_LIST = "list"
KIND_TABLE = "table"
KIND_IMAGE = "image"
KIND_OTHER = "other"

# Allowed extraction methods
METHOD_DIGITAL = "digital"
METHOD_OCR = "ocr"
METHOD_DOCLING = "docling"

_BULLET_PATTERN = re.compile(
    r"^\s*(?:[-•*◦▪►➤✓→·○●]|\d+[.)]\s|[a-zA-Z][.)]\s)\s*"
)

_MAX_HEADING_LENGTH = 90


def _bbox_to_coordinates(bbox: tuple[float, float, float, float]) -> Coordinates:
    x0, y0, x1, y1 = bbox
    return Coordinates(x=round(x0, 2), y=round(y0, 2), width=round(x1 - x0, 2), height=round(y1 - y0, 2))


def _classify_block_kind(block_dict: dict, text: str) -> str:
    """Classify a PyMuPDF text dict block into an allowed kind."""
    if block_dict.get("type") == 1:
        return KIND_IMAGE

    stripped = text.strip()
    if not stripped:
        return KIND_OTHER

    single_line = "\n" not in stripped
    if single_line and len(stripped) <= _MAX_HEADING_LENGTH:
        ends_with_period = stripped.rstrip().endswith(".")
        is_all_caps = stripped.isupper()
        is_title_case = stripped[0].isupper() and not ends_with_period
        if (is_all_caps or is_title_case) and not ends_with_period:
            return KIND_HEADING

    first_line = stripped.split("\n", 1)[0]
    if _BULLET_PATTERN.match(first_line):
        return KIND_LIST

    return KIND_PARAGRAPH


def _blocks_from_page_dict(page_dict: dict, page_number: int, include_coordinates: bool) -> list[Block]:
    """Convert a ``page.get_text("dict")`` structure into ordered blocks.

    Blocks are sorted by reading order: y first, then x (top-to-bottom,
    left-to-right). Only deterministic content (text) participates.
    """
    raw_blocks = page_dict.get("blocks", [])
    if not raw_blocks:
        return []

    prepared: list[tuple[float, float, int, dict, str]] = []
    for index, block_dict in enumerate(raw_blocks):
        bbox = tuple(block_dict.get("bbox", (0.0, 0.0, 0.0, 0.0)))
        x0, y0 = bbox[0], bbox[1]

        text = ""
        if block_dict.get("type") == 0:
            parts = []
            for line in block_dict.get("lines", []):
                spans = [span.get("text", "") for span in line.get("spans", [])]
                parts.append("".join(spans))
            text = "\n".join(parts).strip()

        prepared.append((y0, x0, index, block_dict, text))

    prepared.sort(key=lambda item: (item[0], item[1], item[2]))

    blocks: list[Block] = []
    for reading_order, (y0, x0, _index, block_dict, text) in enumerate(prepared):
        kind = _classify_block_kind(block_dict, text)
        bbox = tuple(block_dict.get("bbox", (0.0, 0.0, 0.0, 0.0)))
        coordinates = _bbox_to_coordinates(bbox) if include_coordinates and len(bbox) == 4 else None
        blocks.append(
            Block(
                id=f"p{page_number}-b{reading_order}",
                kind=kind,
                text=text,
                reading_order=reading_order,
                coordinates=coordinates,
            )
        )
    return blocks


def _spans_from_rects(rows: list, col_count: int) -> dict:
    """Detect (row_span, column_span) per grid position from identical rects.

    PyMuPDF 1.27 reports merged cells as the same rect tuple at every grid
    position the cell covers. Consecutive identical rects (right and down)
    therefore prove spans deterministically.
    """
    grid: list[list] = []
    aligned = True
    for row in rows:
        row_cells = [tuple(c) for c in row.cells]
        if len(row_cells) != col_count:
            aligned = False
        grid.append(row_cells)

    spans: dict = {}
    if not aligned:
        return spans

    covered = [[False] * col_count for _ in grid]
    for r in range(len(grid)):
        for c in range(col_count):
            if covered[r][c]:
                continue
            rect = grid[r][c]
            col_span = 1
            while c + col_span < col_count and grid[r][c + col_span] == rect:
                col_span += 1
            row_span = 1
            while (
                r + row_span < len(grid)
                and c < len(grid[r + row_span])
                and grid[r + row_span][c] == rect
            ):
                row_span += 1
            for rr in range(r, r + row_span):
                for cc in range(c, c + col_span):
                    covered[rr][cc] = True
            spans[(r, c)] = (row_span, col_span)
    return spans


def _tables_from_page(page: fitz.Page, page_number: int, include_coordinates: bool) -> list[Table]:
    """Extract structured tables from a page via ``page.find_tables()``."""
    try:
        found = page.find_tables()
        found_tables = found.tables
    except Exception:
        return []

    tables: list[Table] = []
    for index, table in enumerate(found_tables):
        try:
            text_grid = table.extract()
            rows = list(table.rows)
            col_count = table.col_count
        except Exception:
            continue

        row_count = len(rows)
        spans = _spans_from_rects(rows, col_count)

        cells: list[Cell] = []
        for row_index, row in enumerate(rows):
            row_cells = [tuple(c) for c in row.cells]
            grid_aligned = len(row_cells) == col_count
            for col_index in range(col_count):
                text = ""
                if row_index < len(text_grid) and col_index < len(text_grid[row_index]):
                    cell_text = text_grid[row_index][col_index]
                    if cell_text is not None:
                        text = str(cell_text).strip()

                coordinates = None
                if include_coordinates and grid_aligned and col_index < len(row_cells):
                    cell_bbox = row_cells[col_index]
                    if len(cell_bbox) == 4:
                        coordinates = _bbox_to_coordinates(cell_bbox)

                row_span, col_span = spans.get((row_index, col_index), (1, 1))

                cells.append(
                    Cell(
                        row=row_index,
                        column=col_index,
                        row_span=row_span,
                        column_span=col_span,
                        text=text,
                        coordinates=coordinates,
                    )
                )

        bbox = tuple(table.bbox) if hasattr(table, "bbox") and table.bbox else None
        tables.append(
            Table(
                id=f"p{page_number}-t{index}",
                row_count=row_count,
                column_count=col_count,
                coordinates=_bbox_to_coordinates(bbox) if include_coordinates and bbox and len(bbox) == 4 else None,
                cells=cells,
            )
        )
    return tables


def extract_page(
    page: fitz.Page,
    page_number: int,
    include_tables: bool = True,
    include_coordinates: bool = True,
    ocr_enabled: bool = False,
) -> Page:
    """Extract one page into a layout-aware Page model.

    Scanned pages (no digital text layer) are preserved with empty text and
    ``requires_ocr: true``; text is never fabricated or inferred.
    """
    page_dict = page.get_text("dict")
    blocks = _blocks_from_page_dict(page_dict, page_number, include_coordinates)
    text = "\n\n".join(block.text for block in blocks if block.text).strip()

    warnings: list[str] = []

    if not text:
        scanned = len(page.get_images()) > 0 or len(page.get_text()) == 0
        if scanned:
            warnings.append("scanned_page_no_text")
            page_obj = Page(
                page=page_number,
                text="",
                markdown="",
                content_sha256=sha256_text(""),
                extraction_method=METHOD_OCR if ocr_enabled else METHOD_DIGITAL,
                extraction_confidence=0.0,
                scanned=True,
                requires_ocr=True,
                warnings=warnings,
                blocks=[],
                tables=[],
            )
            if ocr_enabled:
                page_obj.warnings.append("ocr_unavailable_no_ocr_implementation")
            return page_obj
        warnings.append("page_empty")

    markdown = _to_markdown(blocks)

    tables = _tables_from_page(page, page_number, include_coordinates) if include_tables else []

    return Page(
        page=page_number,
        text=text,
        markdown=markdown,
        content_sha256=sha256_text(text),
        extraction_method=METHOD_DIGITAL,
        extraction_confidence=_confidence_for_text(text),
        scanned=False,
        requires_ocr=False,
        warnings=warnings,
        blocks=blocks,
        tables=tables,
    )


def _to_markdown(blocks: list[Block]) -> str:
    """Render blocks into lightweight markdown (deterministic)."""
    lines: list[str] = []
    for block in blocks:
        if block.kind == KIND_HEADING:
            lines.append(f"## {block.text}")
        elif block.kind == KIND_LIST:
            for line in block.text.split("\n"):
                lines.append(f"- {line.lstrip('-•*')}")
        else:
            lines.append(block.text)
    return "\n\n".join(line for line in lines if line.strip())


def _confidence_for_text(text: str) -> float:
    """Deterministic confidence estimate for digital text."""
    if not text:
        return 0.0
    return 0.97
