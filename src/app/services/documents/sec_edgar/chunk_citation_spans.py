"""Project saved filing structure onto immutable stored chunks as citation spans."""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from hashlib import sha256
from re import IGNORECASE, search

from pydantic import JsonValue, TypeAdapter, ValidationError

from app.services.documents.sec_edgar.filing_parsers import (
    ParsedBlock,
    ParsedDocument,
    ParsedSection,
    filing_parser_for_policy,
)
from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    RegulatoryFilingCreateRequest,
)


VERSION = "filing-structure/v3"
SUPPORTED_VERSIONS = frozenset({"filing-structure/v2", VERSION})
_UNIT_QUALIFIER = r"\b(?:dollars\s+in|in)\s+(?:thousands|millions|billions)\b"
_FOOTNOTE_MARKER = r"^\([a-z0-9]+\)"
# Adjacent context stops at these kinds, unlike the wider table test in _tables.
_CONTEXT_BOUNDARY_KINDS = frozenset({"table", "heading"})


class SpanPreparationError(ValueError):
    """Saved filing structure cannot be mapped exactly to the stored chunk."""

    code = "span_preparation_failed"


@dataclass(frozen=True)
class StructuralSpan:
    """One exact original chunk slice with its source table relationship."""

    kind: str
    start: int
    end: int
    text: str
    table_index: int
    row_index: int | None = None


@dataclass(frozen=True)
class StructuralTableRange:
    """The clipped original chunk range occupied by one complete table block."""

    start: int
    end: int
    table_index: int


@dataclass(frozen=True)
class ChunkCitationSpans:
    """Versioned citable spans and table ranges for one verified stored filing chunk."""

    version: str
    document_sha256: str
    chunk_sha256: str
    section_path: str
    spans: tuple[StructuralSpan, ...]
    table_ranges: tuple[StructuralTableRange, ...] = ()


@dataclass(frozen=True)
class VerifiedFiling:
    document: ParsedDocument
    checksum: str

    def section_for_chunk(
        self, section_path: str, chunk_start: int, chunk_content: str, chunk_sha256: str
    ) -> ParsedSection:
        """Locate and verify the exact saved passage before using its structure."""
        if sha256(chunk_content.encode()).hexdigest() != chunk_sha256:
            raise SpanPreparationError("Stored filing chunk checksum differs")
        sections = [
            section
            for section in self.document.sections
            if section.path == section_path
        ]
        if len(sections) != 1:
            raise SpanPreparationError("Filing section is missing or ambiguous")
        section = sections[0]
        chunk_end = chunk_start + len(chunk_content)
        if chunk_start < 0 or section.text[chunk_start:chunk_end] != chunk_content:
            raise SpanPreparationError(
                "Saved filing projection differs from stored chunk"
            )
        return section


def parse_verified_filing(
    *,
    saved_html: bytes,
    chunking_policy: ChunkingPolicy,
    document_sha256: str,
    form_type: str,
    capture_table_cells: bool = False,
) -> VerifiedFiling:
    """Parse the original bytes only after verifying their stored checksum."""
    if sha256(saved_html).hexdigest() != document_sha256:
        raise SpanPreparationError("Saved filing HTML checksum differs")
    try:
        parser = filing_parser_for_policy(
            chunking_policy.policy_id, chunking_policy.version
        )
        document = parser.parse(
            saved_html.decode("utf-8"),
            form_type=form_type,
            capture_table_cells=capture_table_cells,
        )
    except (UnicodeError, ValueError) as exc:
        raise SpanPreparationError("Saved filing HTML cannot be parsed") from exc
    return VerifiedFiling(document, document_sha256)


def project_verified_chunk(
    filing: VerifiedFiling,
    *,
    section_path: str,
    chunk_start: int,
    chunk_content: str,
    chunk_sha256: str,
) -> ChunkCitationSpans:
    """Project a selected chunk using the already verified filing."""
    section = _SectionLayout(
        filing.section_for_chunk(section_path, chunk_start, chunk_content, chunk_sha256)
    )
    window = _ChunkWindow(chunk_start, chunk_content)
    for table_index, block_index in enumerate(_tables(section)):
        table = _verified_table(section, block_index, window)
        window.add_context(_adjacent_context(section, block_index), table_index)
        if table is not None:
            window.add_table(table, _projected_rows(section, table), table_index)
    return window.spans(filing.checksum, chunk_sha256, section_path)


@dataclass(frozen=True)
class _SectionBlock:
    """One section block with its offsets in the section's joined text."""

    block: ParsedBlock
    start: int

    @property
    def end(self) -> int:
        return self.start + len(self.block.text)


class _SectionLayout:
    """A verified section's blocks positioned within its joined text."""

    def __init__(self, section: ParsedSection) -> None:
        # ParsedSection.text joins every block on each access; build it once.
        self.text = section.text
        blocks = []
        offset = 0
        for block in section.blocks:
            blocks.append(_SectionBlock(block, offset))
            offset += len(block.text) + 1
        self.blocks: tuple[_SectionBlock, ...] = tuple(blocks)


@dataclass(frozen=True)
class _RowSpan:
    """One table row located in section offsets."""

    kind: str
    start: int
    end: int
    row_index: int


class _ChunkWindow:
    """The stored chunk's slice of its section; clips and collects its spans."""

    def __init__(self, start: int, content: str) -> None:
        self._start = start
        self._end = start + len(content)
        self._content = content
        self._spans: list[StructuralSpan] = []
        self._table_ranges: list[StructuralTableRange] = []

    def overlaps(self, start: int, end: int) -> bool:
        return self._visible_range(start, end) is not None

    def add_table(
        self, table: _SectionBlock, rows: Iterable[_RowSpan], table_index: int
    ) -> None:
        """Record a visible table's clipped range and each of its rows."""
        visible = self._visible_range(table.start, table.end)
        if visible is not None:
            local_start, local_end = visible
            self._table_ranges.append(
                StructuralTableRange(
                    start=local_start, end=local_end, table_index=table_index
                )
            )
        for row in rows:
            self._add(row.kind, row.start, row.end, table_index, row.row_index)

    def add_context(self, blocks: Iterable[_SectionBlock], table_index: int) -> None:
        """Classify each visible context block as a unit, footnote or nearby text."""
        for block in blocks:
            self._add_context_block(block, table_index)

    def spans(
        self, document_sha256: str, chunk_sha256: str, section_path: str
    ) -> ChunkCitationSpans:
        return ChunkCitationSpans(
            version=VERSION,
            document_sha256=document_sha256,
            chunk_sha256=chunk_sha256,
            section_path=section_path,
            spans=tuple(sorted(self._spans, key=lambda span: (span.start, span.end))),
            table_ranges=tuple(self._table_ranges),
        )

    def _add_context_block(self, block: _SectionBlock, table_index: int) -> None:
        if not self.overlaps(block.start, block.end):
            return
        text = block.block.text
        unit = search(_UNIT_QUALIFIER, text, IGNORECASE)
        if unit is None:
            kind = (
                "footnote"
                if search(_FOOTNOTE_MARKER, text, IGNORECASE)
                else "nearby_text"
            )
            self._add(kind, block.start, block.end, table_index)
            return
        unit_start, unit_end = block.start + unit.start(), block.start + unit.end()
        if self._clipped(block.start, block.end) and self._contains(
            unit_start, unit_end
        ):
            # Keep a fully visible unit qualifier citable inside a clipped block.
            self._add("context_fragment", block.start, unit_start, table_index)
            self._add("unit", unit_start, unit_end, table_index)
            self._add("context_fragment", unit_end, block.end, table_index)
            return
        self._add("unit", block.start, block.end, table_index)

    def _add(
        self,
        kind: str,
        start: int,
        end: int,
        table_index: int,
        row_index: int | None = None,
    ) -> None:
        visible = self._visible_range(start, end)
        if visible is None:
            return
        if self._clipped(start, end):
            kind = "table_fragment" if kind.startswith("table_") else "context_fragment"
        local_start, local_end = visible
        self._spans.append(
            StructuralSpan(
                kind=kind,
                start=local_start,
                end=local_end,
                text=self._content[local_start:local_end],
                table_index=table_index,
                row_index=row_index,
            )
        )

    def _visible_range(self, start: int, end: int) -> tuple[int, int] | None:
        """Return the chunk-local part of a section range, or None if none is visible."""
        visible_start = max(start, self._start)
        visible_end = min(end, self._end)
        if visible_start >= visible_end:
            return None
        return visible_start - self._start, visible_end - self._start

    def _clipped(self, start: int, end: int) -> bool:
        return start < self._start or end > self._end

    def _contains(self, start: int, end: int) -> bool:
        return self._start <= start and end <= self._end


def _tables(section: _SectionLayout) -> Iterator[int]:
    """Yield the index of every table block, visible in the chunk or not."""
    for block_index, positioned in enumerate(section.blocks):
        if positioned.block.is_table or positioned.block.kind == "table":
            yield block_index


def _verified_table(
    section: _SectionLayout, block_index: int, window: _ChunkWindow
) -> _SectionBlock | None:
    """Verify a table block, returning it only when it overlaps the chunk.

    Raises:
        SpanPreparationError: The table differs from the section text, or a
            visible table has no projectable row structure.
    """
    table = section.blocks[block_index]
    if section.text[table.start : table.end] != table.block.text:
        raise SpanPreparationError("Saved table block differs from section text")
    if not window.overlaps(table.start, table.end):
        return None
    if not table.block.rows or table.block.nested_table:
        raise SpanPreparationError("Table structure cannot be projected exactly")
    return table


def _adjacent_context(
    section: _SectionLayout, table_block_index: int
) -> Iterator[_SectionBlock]:
    """Yield the blocks before, then after, a table up to a table or heading."""
    for step in (-1, 1):
        block_index = table_block_index + step
        while (
            0 <= block_index < len(section.blocks)
            and section.blocks[block_index].block.kind not in _CONTEXT_BOUNDARY_KINDS
        ):
            yield section.blocks[block_index]
            block_index += step


def _projected_rows(
    section: _SectionLayout, table: _SectionBlock
) -> Iterator[_RowSpan]:
    """Locate each saved row of a visible table in the section text.

    Raises:
        SpanPreparationError: A row cannot be found, or differs from the section text.
    """
    for row_index, row in enumerate(table.block.rows):
        position = table.block.text.find(row.text, row.search_start)
        if position < 0:
            raise SpanPreparationError("Saved table row cannot be projected exactly")
        start = table.start + position
        end = start + len(row.text)
        if section.text[start:end] != row.text:
            raise SpanPreparationError("Projected table row differs from saved text")
        yield _RowSpan(
            "table_header" if row.header else "table_row", start, end, row_index
        )


_SAVED_CITATION_SPANS = TypeAdapter(ChunkCitationSpans)


def with_citation_spans(
    document: ParsedDocument,
    *,
    document_sha256: str,
    chunks: Sequence[RegulatoryFilingCreateRequest],
) -> list[RegulatoryFilingCreateRequest]:
    """Attach each chunk's structure, projected from the parse that produced it.

    A chunk whose structure cannot be projected exactly keeps no citation spans.
    Span preparation then reparses its filing and reports the same failure.
    """
    filing = VerifiedFiling(document, document_sha256)
    attached = []
    for chunk in chunks:
        metadata = chunk.chunk_metadata
        try:
            citation_spans = project_verified_chunk(
                filing,
                section_path=metadata.section_path,
                chunk_start=metadata.start_offset,
                chunk_content=chunk.chunk_payload.chunk_content,
                chunk_sha256=metadata.chunk_content_sha256,
            )
        except SpanPreparationError:
            saved = None
        else:
            saved = _SAVED_CITATION_SPANS.dump_python(citation_spans, mode="json")
        attached.append(chunk.model_copy(update={"citation_spans": saved}))
    return attached


def saved_citation_spans(saved: JsonValue) -> ChunkCitationSpans | None:
    """Read a chunk's saved citation spans, or None when absent or of an unsupported version.

    Raises:
        SpanPreparationError: Saved citation spans of a supported version are malformed.
    """
    if saved is None:
        return None
    if not isinstance(saved, dict):
        raise SpanPreparationError("Saved filing structure cannot be read")
    if saved.get("version") not in SUPPORTED_VERSIONS:
        return None
    try:
        return _SAVED_CITATION_SPANS.validate_python(saved)
    except ValidationError as exc:
        raise SpanPreparationError("Saved filing structure cannot be read") from exc
