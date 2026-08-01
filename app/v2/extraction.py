"""Page-aware layout extraction using PyMuPDF.

Produces deterministic page text, layout blocks, tables, and scan state.
Reading order is derived from block geometry (top-to-bottom, left-to-right),
never raw PDF object order.

Coordinates are best-effort: they are omitted when unavailable, never
fabricated.
"""

import math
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


def _bbox_to_coordinates(
    bbox: tuple[float, float, float, float],
    page_width: float,
    page_height: float,
) -> Coordinates:
    x0, y0, x1, y1 = bbox
    safe_width = max(page_width, 1.0)
    safe_height = max(page_height, 1.0)
    return Coordinates(
        x=round(max(0.0, min(1.0, x0 / safe_width)), 6),
        y=round(max(0.0, min(1.0, y0 / safe_height)), 6),
        width=round(max(0.0, min(1.0, (x1 - x0) / safe_width)), 6),
        height=round(max(0.0, min(1.0, (y1 - y0) / safe_height)), 6),
    )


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

    page_width = float(page_dict.get("width") or 1.0)
    page_height = float(page_dict.get("height") or 1.0)
    prepared = _column_aware_order(prepared, page_width)

    blocks: list[Block] = []
    for reading_order, (y0, x0, _index, block_dict, text) in enumerate(prepared):
        kind = _classify_block_kind(block_dict, text)
        bbox = tuple(block_dict.get("bbox", (0.0, 0.0, 0.0, 0.0)))
        coordinates = (
            _bbox_to_coordinates(bbox, page_width, page_height)
            if include_coordinates and len(bbox) == 4
            else None
        )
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


def _column_aware_order(prepared: list[tuple], page_width: float) -> list[tuple]:
    """Order full-width framing blocks, then each detected column.

    A large horizontal gap between text-block origins is used as the stable
    column signal. Ordinary indentation is intentionally below the threshold.
    """
    if len(prepared) < 3:
        return sorted(prepared, key=lambda item: (item[0], item[1], item[2]))

    text_items = [item for item in prepared if item[4]]
    origins = sorted({float(item[3].get("bbox", (0, 0, 0, 0))[0]) for item in text_items})
    minimum_gap = max(72.0, page_width * 0.18)
    gaps = [(origins[i + 1] - origins[i], i) for i in range(len(origins) - 1)]
    split_gaps = sorted((gap, index) for gap, index in gaps if gap >= minimum_gap)
    if not split_gaps:
        return sorted(prepared, key=lambda item: (item[0], item[1], item[2]))

    # At most three columns; prefer the widest geometric separations.
    split_indexes = sorted(index for _gap, index in split_gaps[-2:])
    thresholds = [(origins[index] + origins[index + 1]) / 2 for index in split_indexes]

    def column_for(item: tuple) -> int:
        x0 = float(item[3].get("bbox", (0, 0, 0, 0))[0])
        return sum(1 for threshold in thresholds if x0 > threshold)

    column_count = len(thresholds) + 1
    assigned = [(item, column_for(item)) for item in prepared]
    if len({column for item, column in assigned if item[4]}) < 2:
        return sorted(prepared, key=lambda item: (item[0], item[1], item[2]))

    column_items = [[item for item, col in assigned if col == index] for index in range(column_count)]
    column_tops = [min((item[0] for item in items), default=math.inf) for items in column_items]
    column_bottoms = [
        max((float(item[3].get("bbox", (0, 0, 0, 0))[3]) for item in items), default=-math.inf)
        for items in column_items
    ]
    body_top = max(top for top in column_tops if math.isfinite(top))
    body_bottom = max(bottom for bottom in column_bottoms if math.isfinite(bottom))

    leading: list[tuple] = []
    trailing: list[tuple] = []
    body: list[list[tuple]] = [[] for _ in range(column_count)]
    for item, column in assigned:
        bbox = tuple(item[3].get("bbox", (0, 0, 0, 0)))
        y0, y1 = float(bbox[1]), float(bbox[3])
        spans_page = len(bbox) == 4 and (bbox[2] - bbox[0]) >= page_width * 0.55
        if y1 < body_top or (spans_page and y0 <= body_top):
            leading.append(item)
        elif y0 > body_bottom or (spans_page and y1 >= body_bottom):
            trailing.append(item)
        else:
            body[column].append(item)

    # Textboxes report the width of rendered glyphs rather than their layout
    # frame. A footer can therefore look narrow; a large vertical separation
    # from the preceding item in its assigned column is the reliable signal.
    framing_gap = max(72.0, page_width * 0.12)
    for items in body:
        items.sort(key=lambda item: (item[0], item[1], item[2]))
        while len(items) >= 2:
            previous_bbox = tuple(items[-2][3].get("bbox", (0, 0, 0, 0)))
            last_bbox = tuple(items[-1][3].get("bbox", (0, 0, 0, 0)))
            if float(last_bbox[1]) - float(previous_bbox[3]) < framing_gap:
                break
            trailing.append(items.pop())

    ordered = sorted(leading, key=lambda item: (item[0], item[1], item[2]))
    for items in body:
        ordered.extend(sorted(items, key=lambda item: (item[0], item[1], item[2])))
    ordered.extend(sorted(trailing, key=lambda item: (item[0], item[1], item[2])))
    return ordered


def _spans_from_rects(rows: list, col_count: int) -> dict:
    """Detect merged spans while tolerating covered ``None`` cells.

    PyMuPDF versions represent covered cells either as ``None`` or repeated
    rectangles. Geometry from intact rows/columns is used when available;
    malformed entries are ignored rather than crashing the page.
    """
    grid: list[list[Optional[tuple[float, float, float, float]]]] = []
    for row in rows:
        row_cells: list[Optional[tuple[float, float, float, float]]] = []
        for raw_cell in getattr(row, "cells", []):
            try:
                rect = tuple(float(value) for value in raw_cell) if raw_cell is not None else None
                if rect is None or len(rect) != 4 or not all(math.isfinite(value) for value in rect):
                    row_cells.append(None)
                elif rect[2] <= rect[0] or rect[3] <= rect[1]:
                    row_cells.append(None)
                else:
                    row_cells.append(rect)
            except (TypeError, ValueError):
                row_cells.append(None)
        if len(row_cells) < col_count:
            row_cells.extend([None] * (col_count - len(row_cells)))
        elif len(row_cells) > col_count:
            row_cells = row_cells[:col_count]
        grid.append(row_cells)

    spans: dict = {}
    if not grid or col_count <= 0:
        return spans

    column_centres: list[Optional[float]] = []
    for column in range(col_count):
        centres = [
            (row[column][0] + row[column][2]) / 2
            for row in grid
            if row[column] is not None
        ]
        column_centres.append(sum(centres) / len(centres) if centres else None)

    row_centres: list[Optional[float]] = []
    for row in grid:
        centres = [(cell[1] + cell[3]) / 2 for cell in row if cell is not None]
        row_centres.append(sum(centres) / len(centres) if centres else None)

    for r in range(len(grid)):
        for c in range(col_count):
            rect = grid[r][c]
            if rect is None:
                continue
            matching_columns = [
                index
                for index, centre in enumerate(column_centres)
                if centre is not None and rect[0] <= centre <= rect[2]
            ]
            matching_rows = [
                index
                for index, centre in enumerate(row_centres)
                if centre is not None and rect[1] <= centre <= rect[3]
            ]
            col_span = max(1, len(matching_columns))
            row_span = max(1, len(matching_rows))

            # Repeated-rectangle representation used by older PyMuPDF.
            repeated_right = 1
            while c + repeated_right < col_count and grid[r][c + repeated_right] == rect:
                repeated_right += 1
            repeated_down = 1
            while r + repeated_down < len(grid) and grid[r + repeated_down][c] == rect:
                repeated_down += 1
            col_span = max(col_span, repeated_right)
            row_span = max(row_span, repeated_down)
            spans[(r, c)] = (row_span, col_span)
    return spans


def _tables_from_page(
    page: fitz.Page,
    page_number: int,
    include_coordinates: bool,
) -> tuple[list[Table], list[str]]:
    """Extract structured tables from a page via ``page.find_tables()``."""
    try:
        found = page.find_tables()
        found_tables = found.tables
    except Exception as exc:
        return [], [f"table_detection_failed:p{page_number}:{type(exc).__name__}"]

    tables: list[Table] = []
    warnings: list[str] = []
    page_width = float(page.rect.width or 1.0)
    page_height = float(page.rect.height or 1.0)
    for index, table in enumerate(found_tables):
        try:
            text_grid = table.extract()
            rows = list(table.rows)
            col_count = int(table.col_count)
            if col_count <= 0 or not rows:
                raise ValueError("empty_table_geometry")
            spans = _spans_from_rects(rows, col_count)
        except Exception as exc:
            warnings.append(
                f"table_extraction_failed:p{page_number}:t{index}:{type(exc).__name__}"
            )
            continue

        row_count = len(rows)

        cells: list[Cell] = []
        for row_index, row in enumerate(rows):
            raw_cells = list(getattr(row, "cells", []))
            for col_index in range(col_count):
                text = ""
                if row_index < len(text_grid) and col_index < len(text_grid[row_index]):
                    cell_text = text_grid[row_index][col_index]
                    if cell_text is not None:
                        text = str(cell_text).strip()

                raw_cell = raw_cells[col_index] if col_index < len(raw_cells) else None
                coordinates = None
                cell_bbox = None
                try:
                    if raw_cell is not None:
                        candidate = tuple(float(value) for value in raw_cell)
                        if len(candidate) == 4 and all(math.isfinite(value) for value in candidate):
                            cell_bbox = candidate
                except (TypeError, ValueError):
                    cell_bbox = None

                # Covered merged-cell positions have neither geometry nor
                # text and are represented only by the anchor cell span.
                if cell_bbox is None and not text:
                    continue
                if include_coordinates and cell_bbox is not None:
                    coordinates = _bbox_to_coordinates(cell_bbox, page_width, page_height)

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

        try:
            bbox = tuple(float(value) for value in table.bbox) if getattr(table, "bbox", None) else None
            tables.append(
                Table(
                    id=f"p{page_number}-t{index}",
                    row_count=row_count,
                    column_count=col_count,
                    coordinates=(
                        _bbox_to_coordinates(bbox, page_width, page_height)
                        if include_coordinates and bbox and len(bbox) == 4
                        else None
                    ),
                    cells=cells,
                )
            )
        except Exception as exc:
            warnings.append(
                f"table_serialization_failed:p{page_number}:t{index}:{type(exc).__name__}"
            )
    return tables, warnings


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
    warnings: list[str] = []
    parser_failed = False
    try:
        page_dict = page.get_text("dict")
        page_dict.setdefault("width", float(page.rect.width))
        page_dict.setdefault("height", float(page.rect.height))
    except Exception as exc:
        parser_failed = True
        page_dict = {"blocks": [], "width": float(page.rect.width), "height": float(page.rect.height)}
        warnings.append(f"text_parser_failed:{type(exc).__name__}")

    blocks = _blocks_from_page_dict(page_dict, page_number, include_coordinates)
    text = "\n\n".join(block.text for block in blocks if block.text).strip()
    meaningful_chars = _meaningful_character_count(text)
    image_coverage, has_images = _image_coverage(page)
    try:
        has_vector_content = bool(page.get_drawings())
    except Exception:
        has_vector_content = False

    is_blank = meaningful_chars == 0 and not has_images and not has_vector_content and not parser_failed
    scanned = not is_blank and (
        image_coverage > 0.70 or (has_images and meaningful_chars < 80)
    )

    if is_blank:
        warnings.append("blank_page")
    elif scanned:
        warnings.append("scanned_or_image_heavy_page")
    elif meaningful_chars < 80:
        warnings.append(f"low_meaningful_character_count:{meaningful_chars}")

    markdown = _to_markdown(blocks)
    tables: list[Table] = []
    if include_tables and not parser_failed:
        tables, table_warnings = _tables_from_page(page, page_number, include_coordinates)
        warnings.extend(table_warnings)

    confidence = _confidence_for_text(
        text,
        image_coverage=image_coverage,
        parser_warning_count=len([warning for warning in warnings if "failed" in warning]),
        block_count=len([block for block in blocks if block.text]),
        is_blank=is_blank,
    )
    requires_ocr = not is_blank and (
        scanned
        or meaningful_chars < 80
        or image_coverage > 0.70
        or confidence < 0.65
        or parser_failed
    )
    if requires_ocr:
        warnings.append("requires_ocr")
        if ocr_enabled:
            warnings.append("ocr_requested_but_not_executed")

    return Page(
        page=page_number,
        text=text,
        markdown=markdown,
        content_sha256=sha256_text(text),
        extraction_method=METHOD_DIGITAL,
        extraction_confidence=confidence,
        is_blank=is_blank,
        scanned=scanned,
        requires_ocr=requires_ocr,
        image_coverage=image_coverage,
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


def _meaningful_character_count(text: str) -> int:
    return len(re.sub(r"[\s\x00-\x1f\x7f-\x9f�]", "", text))


def _invalid_character_ratio(text: str) -> float:
    if not text:
        return 0.0
    invalid = len(re.findall(r"[�\x00-\x08\x0b\x0c\x0e-\x1f]", text))
    return invalid / len(text)


def _image_coverage(page: fitz.Page) -> tuple[float, bool]:
    page_area = max(float(page.rect.width * page.rect.height), 1.0)
    covered_area = 0.0
    has_images = False
    try:
        for image in page.get_images(full=True):
            xref = image[0]
            rects = page.get_image_rects(xref)
            if rects:
                has_images = True
            for rect in rects:
                clipped = rect & page.rect
                if not clipped.is_empty:
                    covered_area += max(0.0, float(clipped.width * clipped.height))
    except Exception:
        return 0.0, False
    return min(1.0, covered_area / page_area), has_images


def _confidence_for_text(
    text: str,
    *,
    image_coverage: float,
    parser_warning_count: int,
    block_count: int,
    is_blank: bool,
) -> float:
    """Calculate confidence from deterministic extraction-quality signals."""
    if is_blank:
        return 1.0
    meaningful = _meaningful_character_count(text)
    if meaningful == 0:
        return 0.0
    density = meaningful / max(len(text), 1)
    character_signal = min(1.0, meaningful / 200.0)
    block_signal = min(1.0, block_count / 4.0)
    score = (
        0.30
        + (0.45 * character_signal)
        + (0.15 * density)
        + (0.10 * block_signal)
        - (0.45 * image_coverage)
        - (0.50 * _invalid_character_ratio(text))
        - (0.15 * min(parser_warning_count, 2))
    )
    return round(max(0.0, min(1.0, score)), 4)
