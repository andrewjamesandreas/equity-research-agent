"""Reconstruct readable tables from verified stored filing HTML."""

from dataclasses import dataclass
from itertools import takewhile

from app.services.documents.sec_edgar.filing_parsers import (
    ParsedBlock,
    ParsedTableRow,
    is_table_units_label,
)
from app.services.documents.sec_edgar.chunk_citation_spans import parse_verified_filing
from app.services.documents.regulatory_filings.policies import ChunkingPolicy


@dataclass(frozen=True, slots=True)
class FilingTextRange:
    """A half-open Unicode code-point range in the saved chunk."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class FilingTableCell:
    """Visible source text and layout, with no source markup."""

    text: str
    header: bool
    colspan: int
    rowspan: int
    start: int | None
    end: int | None


@dataclass(frozen=True, slots=True)
class FilingTableDisplay:
    """A verified table that can replace one part of the saved chunk visually."""

    start: int
    end: int
    caption: FilingTextRange | None
    header_rows: int
    rows: tuple[tuple[FilingTableCell, ...], ...]
    source_units: str | None


def _header_row(row: ParsedTableRow) -> bool:
    """Identify explicit headers and leading rows styled as headers."""
    return row.header or all(
        cell.header or cell.bold for cell in row.cells if cell.text
    )


def _has_complete_grid(block: ParsedBlock, header_rows: int) -> bool:
    """Check that source spans form a complete grid within their row group."""
    occupied: dict[int, int] = {}
    width = 0
    for index, row in enumerate(block.rows):
        if not row.cells:
            return False
        occupied = {column: end for column, end in occupied.items() if end > index}
        column = 0
        group_end = header_rows if index < header_rows else len(block.rows)
        for cell in row.cells:
            if (
                not 0 < cell.colspan <= 1000
                or not 0 < cell.rowspan <= group_end - index
            ):
                return False
            while column in occupied:
                column += 1
            for slot in range(column, column + cell.colspan):
                if slot in occupied:
                    return False
                occupied[slot] = index + cell.rowspan
            column += cell.colspan
        if index == 0:
            width = len(occupied)
        if len(occupied) != width or max(occupied) != width - 1:
            return False
    return bool(width)


def _project_table(
    block: ParsedBlock,
    *,
    start: int,
    caption: FilingTextRange | None,
    source_units: str | None,
) -> FilingTableDisplay | None:
    """Map complete rows and cells to exact saved text, or leave the table as text."""
    if not block.rows or block.nested_table:
        return None
    if block.has_thead:
        header_rows = sum(row.in_head for row in block.rows)
        if any(not row.in_head for row in block.rows[:header_rows]):
            return None
    else:
        header_rows = sum(1 for _ in takewhile(_header_row, block.rows))
    if not _has_complete_grid(block, header_rows):
        return None

    cursor = 0
    if block.caption:
        if not block.text.startswith(block.caption):
            return None
        cursor = len(block.caption)
        caption = FilingTextRange(caption.start if caption else start, start + cursor)

    rows: list[tuple[FilingTableCell, ...]] = []
    for row_index, row in enumerate(block.rows):
        row_start = block.text.find(row.text, max(cursor, row.search_start))
        if row_start < 0 or block.text[cursor:row_start].strip(" |"):
            return None
        cells: list[FilingTableCell] = []
        cell_cursor = 0
        for cell in row.cells:
            cell_start = cell_end = None
            if cell.text:
                position = row.text.find(cell.text, cell_cursor)
                if position < 0 or row.text[cell_cursor:position].strip(" |"):
                    return None
                cell_cursor = position + len(cell.text)
                cell_start = start + row_start + position
                cell_end = cell_start + len(cell.text)
            cells.append(
                FilingTableCell(
                    text=cell.text,
                    header=cell.header or row_index < header_rows,
                    colspan=cell.colspan,
                    rowspan=cell.rowspan,
                    start=cell_start,
                    end=cell_end,
                )
            )
        if row.text[cell_cursor:].strip(" |"):
            return None
        rows.append(tuple(cells))
        cursor = row_start + len(row.text)
    if block.text[cursor:].strip(" |"):
        return None
    return FilingTableDisplay(
        start=caption.start if caption is not None else start,
        end=start + len(block.text),
        caption=caption,
        header_rows=header_rows,
        rows=tuple(rows),
        source_units=source_units,
    )


def project_filing_tables(
    *,
    saved_html: bytes,
    chunking_policy: ChunkingPolicy,
    document_sha256: str,
    form_type: str,
    section_path: str,
    chunk_start: int,
    chunk_content: str,
    chunk_sha256: str,
) -> tuple[FilingTableDisplay, ...]:
    """Map complete original tables to the exact verified section slice.

    Tables clipped by a chunk boundary and ambiguous layouts remain available
    as original text. Adjacent introductions and explicit unit labels stay with
    the table. Display-only units retain their source wording and have no offset.

    Raises:
        SpanPreparationError: A source checksum or the chunk's place in its
            original section differs from the immutable stored chunk.
    """
    filing = parse_verified_filing(
        saved_html=saved_html,
        chunking_policy=chunking_policy,
        document_sha256=document_sha256,
        form_type=form_type,
        capture_table_cells=True,
    )
    section = filing.section_for_chunk(
        section_path, chunk_start, chunk_content, chunk_sha256
    )

    tables: list[FilingTableDisplay] = []
    position = -chunk_start
    for index, block in enumerate(section.blocks):
        start = position
        end = start + len(block.text)
        position = end + 1
        if not block.is_table or start < 0 or end > len(chunk_content):
            continue

        caption = None
        source_units = block.preceding_units or None
        if index > 0:
            preceding = section.blocks[index - 1]
            caption_start = start - 1 - len(preceding.text)
            is_units = not preceding.is_table and is_table_units_label(preceding.text)
            if is_units and caption_start < 0:
                source_units = source_units or preceding.text
            elif caption_start >= 0 and (
                is_units
                or (preceding.kind == "paragraph" and preceding.text.endswith(":"))
            ):
                caption = FilingTextRange(start=caption_start, end=start - 1)
                if preceding.text == source_units:
                    source_units = None
        table = _project_table(
            block, start=start, caption=caption, source_units=source_units
        )
        if table is not None:
            tables.append(table)
    return tuple(tables)
