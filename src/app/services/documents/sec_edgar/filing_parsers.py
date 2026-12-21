"""Parse SEC filing HTML into the Items each chunk and citation belongs to.

The parser exploits the structure of 10-K, 10-Q and 8-K filings so retrieval
chunks align with the logical organisation of the original document.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import unquote
from re import IGNORECASE, Match, compile, findall, search, sub

from app.services.documents.regulatory_filings.policies import (
    NORMALIZED_FILING_SECTIONS,
    FilingSection,
    expected_filing_parser_version,
)


class UnsupportedFilingFormError(ValueError):
    """Raised when the parser does not support a filing form."""


@dataclass(frozen=True)
class ParsedBlock:
    """One visible, semantic block of filing content."""

    text: str
    kind: str
    anchor: str | None = None
    rows: tuple[ParsedTableRow, ...] = ()
    nested_table: bool = False
    is_table: bool = False
    caption: str = ""
    preceding_units: str = ""
    has_thead: bool = False


@dataclass(frozen=True)
class ParsedTableRow:
    """A source HTML row retained beside unchanged flattened table text."""

    text: str
    header: bool
    search_start: int
    cells: tuple[ParsedTableCell, ...] = ()
    in_head: bool = False
    hrefs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedTableCell:
    """Visible cell text and layout retained for the citation reader."""

    text: str
    header: bool
    bold: bool
    colspan: int
    rowspan: int


@dataclass(frozen=True)
class ParsedSection:
    """One recognised SEC filing section."""

    path: str
    filing_section: FilingSection
    heading: str
    source_anchor: str | None
    blocks: tuple[ParsedBlock, ...]
    part: str | None = None
    item: str | None = None

    @property
    def text(self) -> str:
        """Return the section's visible content with stable block boundaries."""

        return "\n".join(block.text for block in self.blocks)


@dataclass(frozen=True)
class ParsedDocument:
    """In-memory, structured representation of one SEC filing."""

    form_type: str
    sections: tuple[ParsedSection, ...]
    largest_contents_table_item_count: int = 0


@dataclass
class _OpenBlock:
    tag: str
    kind: str
    anchor: str | None
    parts: list[str] = field(default_factory=list)
    has_child_blocks: bool = False
    has_heading_signal: bool = False
    rows: list[ParsedTableRow] = field(default_factory=list)
    nested_table: bool = False
    in_head: bool = False
    caption_start: int | None = None
    caption: str = ""
    preceding_units: str = ""
    has_thead: bool = False


@dataclass
class _OpenRow:
    hrefs: set[str] = field(default_factory=set)
    raw_start: int = 0
    heading_cells: int = 0
    data_cells: int = 0
    cells: list[ParsedTableCell] = field(default_factory=list)
    cell: _OpenCell | None = None


@dataclass
class _OpenCell:
    """Record where cell text starts in the original table's text parts."""

    tag: str
    part_start: int
    bold: bool
    colspan: int
    rowspan: int


_TABLE_UNITS = compile(
    r"\(?(?:amounts? |dollars? |shares? )?in (?:thousands|millions|billions)"
    r"(?:[,;] except [^()]+)?\)?[.:]?",
    IGNORECASE,
)


def is_table_units_label(text: str) -> bool:
    """Recognise a standalone financial table unit including its qualifications."""
    return _TABLE_UNITS.fullmatch(text) is not None


def _cell_span(value: str | None) -> int:
    """Return zero for spans that cannot be rendered without guessing."""
    if value is None:
        return 1
    if not value.isascii() or not value.isdecimal() or len(value) > 4:
        return 0
    return int(value)


class _VisibleBlockExtractor(HTMLParser):
    """Extract visible semantic blocks and anchors from filing HTML."""

    _HIDDEN_TAGS = {"head", "ix:header", "ix:hidden", "nav", "script", "style"}
    _VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
    _BLOCK_TAGS = {
        "div": "paragraph",
        "h1": "heading",
        "h2": "heading",
        "h3": "heading",
        "h4": "heading",
        "h5": "heading",
        "h6": "heading",
        "li": "list_item",
        "p": "paragraph",
        "table": "table",
    }

    def __init__(
        self, *, capture_table_cells: bool = False, capture_links: bool = False
    ) -> None:
        super().__init__(convert_charrefs=True)
        self._capture_table_cells = capture_table_cells
        self.fragment_positions: dict[str, int] | None = {} if capture_links else None
        self.blocks: list[ParsedBlock] = []
        self._hidden_depth = 0
        self._open_blocks: list[_OpenBlock] = []
        self._open_rows: list[_OpenRow] = []
        self._adjacent_anchor: str | None = None
        self.linked_titles: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_depth:
            if tag not in self._VOID_TAGS:
                self._hidden_depth += 1
            return
        attributes = dict(attrs)
        if self._starts_hidden_subtree(tag, attributes):
            self._hidden_depth = 1
            return

        anchor = attributes.get("id") or attributes.get("name")
        if anchor is not None:
            self._adjacent_anchor = anchor

        if self.fragment_positions is not None:
            names = {
                attributes.get("id"),
                attributes.get("name") if tag == "a" else None,
            }
            for name in names:
                if name:
                    # Record duplicate IDs as unusable even if they map to the same block.
                    self.fragment_positions[name] = (
                        -1 if name in self.fragment_positions else len(self.blocks)
                    )
            if tag == "a" and self._open_rows and (href := attributes.get("href")):
                self._open_rows[-1].hrefs.add(href)

        kind = self._BLOCK_TAGS.get(tag)
        heading_signal = self._has_heading_signal(tag, attributes)
        if kind is not None:
            preceding_units = ""
            if tag == "table":
                for open_block in self._open_blocks:
                    if open_block.tag == "table":
                        open_block.nested_table = True
                if self._capture_table_cells and self._open_blocks:
                    parent = self._open_blocks[-1]
                    # A div containing a table does not become a stored text block.
                    if parent.tag == "div" and not parent.has_child_blocks:
                        prefix = " ".join("".join(parent.parts).split())
                        if is_table_units_label(prefix):
                            preceding_units = prefix
            if heading_signal:
                kind = "heading"
            if self._open_blocks:
                self._open_blocks[-1].has_child_blocks = True
            self._open_blocks.append(
                _OpenBlock(
                    tag=tag,
                    kind=kind,
                    anchor=anchor,
                    preceding_units=preceding_units,
                    has_heading_signal=heading_signal,
                )
            )
        elif heading_signal and self._open_blocks:
            self._open_blocks[-1].has_heading_signal = True
        elif tag in {"br", "tr"} and self._open_blocks:
            self._open_blocks[-1].parts.append("\n")
        elif tag in {"td", "th"} and self._open_blocks:
            self._open_blocks[-1].parts.append(" | ")
        if tag == "tr" and any(block.tag == "table" for block in self._open_blocks):
            table = next(
                block for block in reversed(self._open_blocks) if block.tag == "table"
            )
            self._open_rows.append(
                _OpenRow(raw_start=sum(len(part) for part in table.parts))
            )
        elif tag in {"td", "th"} and self._open_rows:
            if tag == "th":
                self._open_rows[-1].heading_cells += 1
            else:
                self._open_rows[-1].data_cells += 1
        if self._capture_table_cells and self._open_blocks:
            self._capture_table_start(tag, attributes, heading_signal)

    def _open_table(self) -> _OpenBlock | None:
        """Return the innermost table being parsed."""
        return next(
            (block for block in reversed(self._open_blocks) if block.tag == "table"),
            None,
        )

    def _capture_table_start(
        self, tag: str, attributes: dict[str, str | None], bold: bool
    ) -> None:
        """Record display metadata without adding to the saved text."""
        if tag not in {"caption", "thead", "td", "th", "b", "strong"} and not bold:
            return
        table = self._open_table()
        if table is None:
            return
        if tag == "caption":
            table.caption_start = len(table.parts)
        elif tag == "thead":
            table.in_head = True
            table.has_thead = True
        elif self._open_rows:
            row = self._open_rows[-1]
            if tag in {"td", "th"}:
                row.cell = _OpenCell(
                    tag=tag,
                    part_start=len(table.parts),
                    bold=bold,
                    colspan=_cell_span(attributes.get("colspan")),
                    rowspan=_cell_span(attributes.get("rowspan")),
                )
            elif row.cell is not None and (bold or tag in {"b", "strong"}):
                row.cell.bold = True

    def _capture_table_end(self, tag: str) -> None:
        """Read the cell or caption from the same parts as the saved text."""
        table = self._open_table()
        if table is None:
            return
        if tag == "caption" and table.caption_start is not None:
            table.caption = sub(
                r"\s+", " ", "".join(table.parts[table.caption_start :])
            ).strip()
            table.caption_start = None
        elif tag == "thead":
            table.in_head = False
        elif self._open_rows:
            row = self._open_rows[-1]
            cell = row.cell
            if cell is not None and cell.tag == tag:
                text = sub(r"\s+", " ", "".join(table.parts[cell.part_start :])).strip()
                row.cells.append(
                    ParsedTableCell(
                        text=text,
                        header=tag == "th",
                        bold=cell.bold,
                        colspan=cell.colspan,
                        rowspan=cell.rowspan,
                    )
                )
                row.cell = None

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_depth:
            if tag not in self._VOID_TAGS:
                self._hidden_depth -= 1
            return
        if self._capture_table_cells and tag in {"caption", "thead", "td", "th"}:
            self._capture_table_end(tag)
        if tag == "tr" and self._open_rows:
            row = self._open_rows.pop()
            table = self._open_table()
            if table is not None:
                raw_table = "".join(table.parts)
                text = sub(r"\s+", " ", raw_table[row.raw_start :]).strip(" |")
                if not text:
                    return
                prefix = raw_table[: row.raw_start]
                search_start = len(sub(r"\s+", " ", prefix).strip(" |"))
                table.rows.append(
                    ParsedTableRow(
                        text=text,
                        header=row.heading_cells > 0 and row.data_cells == 0,
                        search_start=search_start,
                        cells=tuple(row.cells),
                        in_head=table.in_head,
                        hrefs=tuple(sorted(row.hrefs)),
                    )
                )
            return
        if not self._open_blocks:
            return
        if self._open_blocks[-1].tag != tag:
            return

        block = self._open_blocks.pop()
        text = sub(r"\s+", " ", "".join(block.parts)).strip(" |")
        inside_table = any(
            open_block.tag == "table" for open_block in self._open_blocks
        )
        # Some converted filings wrap an empty anchor div inside the title div.
        # The parent text is excluded from ordinary blocks; keep its short title
        # as corroboration for that fragment without changing historical offsets.
        if (
            self.fragment_positions is not None
            and self._adjacent_anchor
            and not inside_table
            and block.tag == "div"
            and block.has_child_blocks
            and 0 < len(text) <= 300
        ):
            self.linked_titles.setdefault(self._adjacent_anchor, text)
        if (
            text
            and not inside_table
            and not (block.tag == "div" and block.has_child_blocks)
        ):
            self.blocks.append(
                ParsedBlock(
                    text=text,
                    kind="heading" if block.has_heading_signal else block.kind,
                    anchor=block.anchor or self._adjacent_anchor,
                    rows=tuple(block.rows),
                    nested_table=block.nested_table,
                    is_table=block.tag == "table",
                    caption=block.caption,
                    preceding_units=block.preceding_units,
                    has_thead=block.has_thead,
                )
            )
            self._adjacent_anchor = None

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            for block in self._open_blocks:
                block.parts.append(data)

    @classmethod
    def _starts_hidden_subtree(
        cls, tag: str, attributes: dict[str, str | None]
    ) -> bool:
        """Return whether an element and all of its descendants are invisible."""

        style = (attributes.get("style") or "").lower()
        return (
            tag in cls._HIDDEN_TAGS
            or (attributes.get("aria-hidden") or "").lower() == "true"
            or search(r"display\s*:\s*none(?:\s*;|\s*$)", style) is not None
        )

    @staticmethod
    def _has_heading_signal(tag: str, attributes: dict[str, str | None]) -> bool:
        """Return whether an element conveys a visual or semantic heading signal."""

        style = (attributes.get("style") or "").lower()
        css_class = (attributes.get("class") or "").lower()
        return (
            tag.startswith("h")
            or attributes.get("role") == "heading"
            or "heading" in css_class
            or (
                "font-weight" in style
                and any(
                    weight in style for weight in ("bold", "600", "700", "800", "900")
                )
            )
        )


class _SectionBuilder:
    """Assemble parsed sections while form-specific logic recognises boundaries."""

    def __init__(self) -> None:
        self._sections: list[ParsedSection] = []
        self._path: str | None = None
        self._filing_section: FilingSection | None = None
        self._heading: str | None = None
        self._source_anchor: str | None = None
        self._blocks: list[ParsedBlock] = []
        self._part: str | None = None
        self._item: str | None = None

    def start(
        self,
        *,
        path: str | None,
        filing_section: FilingSection | None,
        heading: str | None,
        source_anchor: str | None,
        part: str | None,
        item: str | None,
    ) -> None:
        """Finish the current section and start a recognised boundary."""

        self.finish()
        self._path = path
        self._filing_section = filing_section
        self._heading = heading
        self._source_anchor = source_anchor
        self._part = part
        self._item = item

    def append(self, block: ParsedBlock) -> None:
        """Add visible content to the current recognised section."""

        if self._filing_section is not None:
            self._blocks.append(block)

    def finish(self) -> None:
        """Materialise a non-empty current section and reset the builder."""

        if (
            self._path is not None
            and self._filing_section is not None
            and self._heading is not None
            and self._blocks
        ):
            self._sections.append(
                ParsedSection(
                    path=self._path,
                    filing_section=self._filing_section,
                    heading=self._heading,
                    source_anchor=self._source_anchor,
                    blocks=tuple(self._blocks),
                    part=self._part,
                    item=self._item,
                )
            )
        self._path = None
        self._filing_section = None
        self._heading = None
        self._source_anchor = None
        self._blocks = []
        self._part = None
        self._item = None

    def build(self) -> list[ParsedSection]:
        """Finish the final section and return the accumulated result."""

        self.finish()
        return self._sections


@dataclass(frozen=True)
class _LinkedItem:
    part: str
    item: str
    heading: str
    anchor: str
    includes_first_block: bool = False


class SecFilingHtmlParser:
    """Recover the Items of 10-K, 10-Q and 8-K filings from their HTML.

    Annual and current reports recognise Item captions in the body, including
    lettered 8-K Items and layout-supported captions. Quarterly reports
    recognise outline labels in body text and layout tables, then recover
    missing Items from the filing's own forward contents links.
    """

    parser_version = "current-report-layout/v27"

    _SUPPORTED_FORMS = frozenset({"8-K", "10-K", "10-Q"})
    _ITEM_HEADING = compile(r"^item\s+([0-9]+[a-z]?)\s*[.:-]?\s*(.*)$", IGNORECASE)
    _EIGHT_K_ITEM_HEADING = compile(
        r"^item\s+([1-9]\.[0-9]{2})\s*[.:-]?\s*(.*)$", IGNORECASE
    )
    _PART_HEADING = compile(r"^part\s+([ivx]+)\s*[.:-]?\s*(.*)$", IGNORECASE)
    _CONTINUED_HEADING = compile(r"\(\s*continued\s*\)\s*\.?\s*$", IGNORECASE)

    # A dot followed by a digit belongs to an embedded decimal disclosure.
    _QUARTERLY_ITEM = compile(
        r"^item\s+([0-9]+[a-z]?)(?!\.[0-9])(?=$|[\s.:-])\s*[.:-]?\s*(.*)$",
        IGNORECASE,
    )
    _QUARTERLY_TITLES = {
        ("I", "1"): {
            "financial statements",
            "financial statements and supplementary data",
        },
        ("I", "2"): {
            "management's discussion and analysis of financial condition and results of operations"
        },
        ("I", "3"): {"quantitative and qualitative disclosures about market risk"},
        ("I", "4"): {"controls and procedures"},
        ("II", "1"): {"legal proceedings"},
        ("II", "1A"): {"risk factors"},
        ("II", "2"): {"unregistered sales of equity securities and use of proceeds"},
        ("II", "3"): {"defaults upon senior securities"},
        ("II", "4"): {"mine safety disclosures"},
        ("II", "5"): {"other information"},
        ("II", "6"): {"exhibits"},
    }
    _OUTLINE_NUMBER = compile(
        r"(?:item\s+[0-9]+[a-z]?|part\s+[ivx]+)[.:-]?", IGNORECASE
    )
    _PART_TITLES = {"I": "financial information", "II": "other information"}
    _PAGE_LEADER = compile(r"(?:\.\s*){2,}\d+\s*$|…+\s*\d+\s*$")
    _REFERENCE_PREDICATE = compile(
        r"(?:is|are|was|were|has|have|can|will|may|shall|refers?|discusses|describes)\b"
    )

    _ANNUAL_LABEL = compile(
        r"^item\s+(1[0-6]|[1-9])([a-c]?)(?![\dA-Za-z]|\.\d)", IGNORECASE
    )
    _CURRENT_LABEL = compile(
        r"^item\s+([1-9]\.\d{2})(?!\d)(?:\s*\((?P<subsection>[a-z])\))?",
        IGNORECASE,
    )
    _EVENT_NUMBER = compile(r"[1-9]\.\d{2}")
    _ITEM_LIST = compile(
        r"items?\s+([1-9]\.\d{2}(?:(?:,\s*(?:and\s+)?|\s+(?:and|or)\s+)(?:item\s+)?[1-9]\.\d{2})+)\.?",
        IGNORECASE,
    )
    _JOINT_LABEL = compile(r"\s+(?:and|or)\s+(?=item\s+\d)", IGNORECASE)
    # Common opening words of SEC captions supply positive evidence for
    # unstyled lines and layout tables. The number alone also occurs in prose
    # and numbered inventory rows. Wording after the opening can vary.
    _CAPTION_OPENINGS = {
        "1": ("business", "description of business"),
        "1A": ("risk factor",),
        "1B": ("unresolved staff",),
        "1C": ("cybersecurity", "cyber security"),
        "2": ("properties", "description of propert"),
        "3": ("legal proceeding",),
        "4": ("mine safety", "submission of matters"),
        "5": ("market for", "market information"),
        "6": ("reserved", "[reserved", "selected", "financial data"),
        "7": ("management",),
        "7A": ("quantitative", "market risk"),
        "8": ("financial statement", "consolidated financial"),
        "9": ("changes in",),
        "9A": ("controls and",),
        "9B": ("other information",),
        "9C": ("disclosure",),
        "10": ("directors", "corporate governance"),
        "11": ("executive compensation",),
        "12": ("security ownership", "beneficial ownership"),
        "13": (
            "certain relation",
            "related",
        ),
        "14": ("principal account",),
        "15": ("exhibit", "financial statement"),
        "16": ("form 10-k summary", "summary"),
        "1.01": ("entry into",),
        "1.02": ("termination of",),
        "1.03": ("bankruptcy",),
        "1.04": ("mine safety",),
        "1.05": ("material cybersecurity",),
        "2.01": ("completion of",),
        "2.02": ("results of",),
        "2.03": ("creation of",),
        "2.04": ("triggering events",),
        "2.05": ("costs associated",),
        "2.06": ("material impairment",),
        "3.01": ("notice of",),
        "3.02": ("unregistered sale",),
        "3.03": ("material modification",),
        "4.01": ("changes in", "change in"),
        "4.02": ("non-reliance", "nonreliance"),
        "5.01": ("changes in control", "change in control"),
        "5.02": ("departure", "appointment", "election", "compensatory"),
        "5.03": ("amendment",),
        "5.04": ("temporary suspension",),
        "5.05": ("amendment",),
        "5.06": ("change in shell",),
        "5.07": ("submission of",),
        "5.08": ("shareholder director",),
        "6.01": ("abs informational",),
        "6.02": ("change of",),
        "6.03": ("change in",),
        "6.04": ("failure to",),
        "6.05": ("securities act",),
        "7.01": ("regulation fd",),
        "8.01": ("other event",),
        "9.01": ("financial statement", "exhibit"),
    }
    _PROSE_START = compile(
        r"^(?:of|in|under|above|below|on|to|for|as|herein|thereof)\b", IGNORECASE
    )
    _PROSE_VERB = compile(
        r"\b(?:is|are|was|were|has|have|can|could|must|should|would|shall|will|may|contains?|provides?|includes?|refers?|appears?|incorporated|discussed|described|see)\b",
        IGNORECASE,
    )
    _PAGE_NUMBER = compile(r"(?:\s|\.{2,})[A-Z]?-?\d+\.?$")

    _CONTENTS_ITEM = compile(r"^item\s+(\d+(?:\.?[a-z])?)(?=[\s|.:–—-]|$)", IGNORECASE)
    _STATEMENT_TITLE = compile(
        r"(?:(?:unaudited|interim|condensed|consolidated) )*(?:balance sheets?|statements? of financial position)(?:\s*[-—–(]\s*unaudited\)?)?\.?",
        IGNORECASE,
    )
    _CONTENTS_PART = compile(r"^part\s+(II|I)\b", IGNORECASE)

    def parse(
        self, html: str, *, form_type: str, capture_table_cells: bool = False
    ) -> ParsedDocument:
        """Parse sections and optionally retain the original table cell layout.

        Raises:
            UnsupportedFilingFormError: The form is not a 10-K, 10-Q or 8-K.
        """

        if form_type not in self._SUPPORTED_FORMS:
            raise UnsupportedFilingFormError(
                f"Document Chunking parsing does not support {form_type}"
            )
        if form_type == "10-Q":
            return self._parse_quarterly(html, capture_table_cells=capture_table_cells)
        extractor = _VisibleBlockExtractor(capture_table_cells=capture_table_cells)
        extractor.feed(html)
        extractor.close()
        return self._parse_body_items(extractor.blocks, form_type=form_type)

    def _parse_quarterly(
        self, html: str, *, capture_table_cells: bool
    ) -> ParsedDocument:
        """Recover missing quarterly Items from the filing's forward contents links."""

        extractor = _VisibleBlockExtractor(
            capture_table_cells=capture_table_cells, capture_links=True
        )
        extractor.feed(html)
        extractor.close()
        blocks = extractor.blocks
        original = self._parse_quarterly_items(blocks)
        present = {(s.part, s.item) for s in original.sections}
        for i, block in enumerate(blocks):
            if not block.is_table:
                continue
            links = self._contents_links(
                block, i, extractor.fragment_positions or {}, len(blocks)
            )
            if not links:
                continue
            boundaries = {}
            for (start, entry), limit in zip(
                links, [pos for pos, _ in links[1:]] + [len(blocks)], strict=True
            ):
                if (entry.part, entry.item) in present:
                    continue
                boundary = self._body_boundary(
                    blocks,
                    start,
                    limit,
                    entry,
                    extractor.linked_titles.get(entry.anchor),
                )
                if boundary:
                    position, item = boundary
                    boundaries[position] = item
            if boundaries:
                recovered = self._parse_quarterly_items(blocks, linked=boundaries)
                # A misdirected Item 1 link must never move a recognised Part II
                # heading into Part I. Preserve existing headings in source order.
                prior = [
                    (s.path, s.source_anchor, s.heading) for s in original.sections
                ]
                retained = [
                    (s.path, s.source_anchor, s.heading)
                    for s in recovered.sections
                    if (s.part, s.item) in present
                ]
                if retained == prior:
                    return recovered
            break
        return original

    def _parse_quarterly_items(
        self,
        blocks: list[ParsedBlock],
        *,
        linked: dict[int, _LinkedItem] | None = None,
    ) -> ParsedDocument:
        """Recognise Part and Item boundaries and measure the contents tables."""

        builder = _SectionBuilder()
        part: str | None = None
        largest_contents_table_item_count = 0
        for index, block in enumerate(blocks):
            if linked and (boundary := linked.get(index)):
                part = boundary.part
                builder.start(
                    path=self._section_path(part=part, item=boundary.item),
                    filing_section=NORMALIZED_FILING_SECTIONS[
                        ("10-Q", part, boundary.item)
                    ],
                    heading=boundary.heading,
                    source_anchor=boundary.anchor,
                    part=part,
                    item=boundary.item,
                )
                if not boundary.includes_first_block:
                    continue
            if (
                block.is_table
                and index > 0
                and blocks[index - 1].text.casefold() == "table of contents"
            ):
                item_count = self._count_contents_items(block, form_type="10-Q")
                largest_contents_table_item_count = max(
                    largest_contents_table_item_count, item_count
                )
                if item_count >= 2:
                    continue
            if self._is_continued_item_heading(block.text, form_type="10-Q"):
                continue
            heading = self._quarterly_heading_text(block, part=part)
            if heading is None:
                builder.append(block)
                continue
            part_match = self._PART_HEADING.match(heading)
            if part_match is not None:
                part = part_match.group(1).upper()
                continue
            match = self._QUARTERLY_ITEM.match(heading)
            if match is not None:
                if part is None:
                    continue
                item = match.group(1).upper()
                builder.start(
                    path=self._section_path(part=part, item=item),
                    filing_section=NORMALIZED_FILING_SECTIONS.get(
                        ("10-Q", part, item), FilingSection.UNKNOWN
                    ),
                    heading=block.text,
                    source_anchor=block.anchor,
                    part=part,
                    item=item,
                )
                continue
            builder.append(block)
        return ParsedDocument(
            form_type="10-Q",
            sections=tuple(builder.build()),
            largest_contents_table_item_count=largest_contents_table_item_count,
        )

    def _quarterly_heading_text(
        self, block: ParsedBlock, *, part: str | None
    ) -> str | None:
        """Return a quarterly outline label in body text or a layout table."""

        separate_title_cell = False
        if block.is_table:
            # Layout tables put the number and title side by side or on two rows.
            if len(block.rows) > 2:
                return None
            cells = [
                cell.strip()
                for row in block.rows
                for cell in row.text.split("|")
                if cell.strip()
            ]
            if not 1 <= len(cells) <= 2 or cells[-1].isdecimal():
                return None
            separate_title_cell = len(cells) == 2
            if separate_title_cell and not self._OUTLINE_NUMBER.fullmatch(cells[0]):
                return None
            text = " ".join(cells)
        elif block.kind in {"paragraph", "heading"}:
            text = block.text
        else:
            return None

        if not text.casefold().startswith(("part ", "item ")):
            return None
        text = text.replace("—", "-").replace("–", "-")
        if self._PAGE_LEADER.search(text):
            return None
        label = text.casefold().replace("’", "'").rstrip(".")
        part_match = self._PART_HEADING.fullmatch(label)
        if part_match:
            number, title = part_match.groups()
            if number.upper() in self._PART_TITLES and (
                not title or self._PART_TITLES[number.upper()] == title
            ):
                return text
        item_match = self._ITEM_HEADING.fullmatch(label)
        if part is not None and item_match:
            number, title = item_match.groups()
            captions = self._QUARTERLY_TITLES.get((part, number.upper()), ())
            if title in captions:
                return text
            if self._REFERENCE_PREDICATE.match(title):
                return None
            if captions and title:
                # A known caption must occupy the whole heading. Its appearance
                # at the start of an emphasised sentence is a body reference.
                if any(title.startswith(caption + " ") for caption in captions):
                    return None
                # Without the caption, a styled variant needs a separator between
                # the number and its title, as in "Item 3. Default Upon ...".
                after_number = label[item_match.end(1) :].lstrip()
                if not separate_title_cell and not after_number.startswith(
                    (".", ":", "-")
                ):
                    return None
        return text if block.kind == "heading" else None

    def _parse_body_items(
        self, blocks: list[ParsedBlock], *, form_type: str
    ) -> ParsedDocument:
        """Recognise annual and current report Items independently of HTML styling."""

        # Each block can belong to several current-report Items. Keep one
        # ordered body per Item even when a later caption narrows that group.
        active: dict[str, ParsedBlock] = {}
        first_heading: dict[str, ParsedBlock] = {}
        bodies: dict[str, list[ParsedBlock]] = {}
        has_body = False
        contents_count = 0
        for i, block in enumerate(blocks):
            if (
                block.is_table
                and i
                and blocks[i - 1].text.casefold() == "table of contents"
            ):
                count = self._count_contents_items(block, form_type=form_type)
                contents_count = max(contents_count, count)
                if count >= 2 or form_type == "8-K":
                    continue
            if self._is_continued_item_heading(block.text, form_type=form_type):
                continue
            following = blocks[i + 1] if i + 1 < len(blocks) else None
            items = self._body_items(block, form_type, following)
            if len(items) == 1 and items[0] in active and form_type == "8-K":
                label = self._CURRENT_LABEL.match(block.text)
                if label and label.lastgroup == "subsection":
                    # A lettered caption belongs to the open parent, including when
                    # it narrows a group of Items that previously shared a passage.
                    active = {items[0]: active[items[0]]}
                    items = ()
            if not items:
                for item, heading in active.items():
                    first_heading.setdefault(item, heading)
                    bodies.setdefault(item, []).append(block)
                has_body = bool(active)
                continue
            # Only consecutive disclosure captions introduce a shared body.
            # An exhibit index or annual Item always starts an independent body.
            if has_body or form_type != "8-K" or "9.01" in (*active, *items):
                active.clear()
            has_body = False
            for item in items:
                active.setdefault(item, block)
        sections = tuple(
            ParsedSection(
                path=self._section_path(part=None, item=item),
                filing_section=NORMALIZED_FILING_SECTIONS.get(
                    (form_type, item), FilingSection.UNKNOWN
                ),
                heading=first_heading[item].text,
                source_anchor=first_heading[item].anchor,
                blocks=tuple(body),
                item=item,
            )
            for item, body in bodies.items()
        )
        return ParsedDocument(form_type, sections, contents_count)

    def _body_items(
        self, block: ParsedBlock, form: str, following: ParsedBlock | None
    ) -> tuple[str, ...]:
        text = block.text
        if not text.casefold().startswith(("item ", "items ")):
            return ()
        label_and_title_row = False
        if block.is_table:
            cells = [
                cell.strip()
                for row in block.rows
                for cell in row.text.split("|")
                if cell.strip()
            ]
            if block.nested_table or len(block.rows) > 2 or not 1 <= len(cells) <= 2:
                return ()
            label = self._CURRENT_LABEL if form == "8-K" else self._ANNUAL_LABEL
            if len(cells) == 2 and not label.fullmatch(cells[0].rstrip(".:- ")):
                return ()
            label_and_title_row = len(cells) == 2
            text = " ".join(cells)
        elif block.kind not in {"heading", "paragraph"}:
            return ()
        if len(text) > 300 or self._PAGE_LEADER.search(text):
            return ()

        if form == "8-K" and (group := self._ITEM_LIST.fullmatch(text)):
            return tuple(dict.fromkeys(self._EVENT_NUMBER.findall(group[1])))
        labels = self._JOINT_LABEL.split(text) if form == "8-K" else [text]
        items = []
        for label_text in labels:
            pattern = self._CURRENT_LABEL if form == "8-K" else self._ANNUAL_LABEL
            match = pattern.match(label_text)
            if match is None:
                return ()
            caption = label_text[match.end() :].strip(" .:–—-")
            use_layout = (
                form == "8-K"
                and bool(caption)
                and (
                    label_and_title_row
                    or (
                        block.kind == "paragraph"
                        and caption[0].isupper()
                        and following is not None
                        and following.kind in {"paragraph", "list_item"}
                        and not following.text.casefold().startswith(
                            ("item ", "items ", "signature")
                        )
                    )
                )
            )
            if not caption and block.kind != "heading" and following is not None:
                # Some filers put the number and its standalone caption in
                # adjacent paragraphs. Keep the caption in the source body.
                if (
                    following.is_table
                    or following.kind not in {"paragraph", "heading"}
                    or len(following.text) > 300
                ):
                    return ()
                caption = following.text
            if (
                caption.startswith("(")
                or self._PAGE_NUMBER.search(caption)
                or self._PROSE_START.match(caption)
                or self._PROSE_VERB.search(caption)
                or search(r"\bitems?\s+\d", caption, IGNORECASE)
            ):
                return ()
            if caption and not (caption[0].isalpha() or caption.startswith("[")):
                return ()
            item = match[1] if form == "8-K" else "".join(match.groups()).upper()
            if (
                (block.kind != "heading" or block.is_table)
                and not use_layout
                and not caption.casefold().startswith(
                    self._CAPTION_OPENINGS.get(item, ())
                )
            ):
                return ()
            items.append(item)
        return tuple(dict.fromkeys(items))

    def _contents_links(
        self,
        table: ParsedBlock,
        contents_position: int,
        targets: dict[str, int],
        block_count: int,
    ) -> list[tuple[int, _LinkedItem]]:
        part = None
        seen = set()
        links: list[tuple[int, _LinkedItem]] = []
        for row in table.rows:
            text = " ".join(row.text.replace("|", " ").split())
            if match := self._CONTENTS_PART.match(text):
                part = match[1].upper()
                continue
            match = self._CONTENTS_ITEM.match(text)
            if not part or not match:
                continue
            item = match[1].replace(".", "").upper()
            if (part, item) not in self._QUARTERLY_TITLES:
                continue
            if (part, item) in seen:
                return []
            seen.add((part, item))
            if len(row.hrefs) != 1 or not row.hrefs[0].startswith("#"):
                continue
            anchor = unquote(row.hrefs[0][1:])
            pos = targets.get(anchor, -1)
            if contents_position < pos < block_count:
                if links and pos <= links[-1][0]:
                    return []
                links.append((pos, _LinkedItem(part, item, text, anchor)))
        return links if len(seen) >= 2 else []

    def _body_boundary(
        self,
        blocks: list[ParsedBlock],
        start: int,
        limit: int,
        entry: _LinkedItem,
        linked_title: str | None,
    ) -> tuple[int, _LinkedItem] | None:
        def caption(title: str) -> str:
            return (
                self._CONTENTS_ITEM.sub("", title, count=1).strip(" |.:–—-").casefold()
            )

        expected = sub(r"\s+(?:[a-z]-)?\d+$", "", caption(entry.heading))

        def matches_heading(text: str) -> bool:
            match = self._CONTENTS_ITEM.match(text)
            if not match or match[1].replace(".", "").upper() != entry.item:
                return False
            title = caption(text)
            # A link to a sentence referring to the Item cannot establish a boundary.
            return bool(
                title
                and len(text) <= 300
                and bool(
                    set(findall(r"[a-z]{4,}", expected))
                    & set(findall(r"[a-z]{4,}", title))
                )
                and not self._PROSE_VERB.search(title)
                and not self._REFERENCE_PREDICATE.match(title)
                and not self._PROSE_START.match(title)
                and not search(r"\bitem\s+\d", title, IGNORECASE)
            )

        if linked_title and matches_heading(linked_title):
            return start, _LinkedItem(
                entry.part, entry.item, linked_title, entry.anchor, True
            )

        # Allow short page furniture between a target and its heading; never
        # cross a conflicting Part, another Item, or the next linked target.
        for offset, block in enumerate(blocks[start : min(start + 5, limit)]):
            text = block.text
            if part := self._CONTENTS_PART.match(text):
                if part[1].upper() != entry.part:
                    return None
                continue
            if self._CONTENTS_ITEM.match(text):
                if not matches_heading(text):
                    return None
                return start + offset, _LinkedItem(
                    entry.part, entry.item, text, entry.anchor
                )
            title = text.casefold().strip(" .:-")
            if (
                title == expected
                or (
                    (entry.part, entry.item) == ("I", "1")
                    and self._STATEMENT_TITLE.fullmatch(title)
                )
                or (
                    (entry.part, entry.item) == ("II", "6")
                    and block.is_table
                    and block.rows
                    and search(
                        r"^exhibit\s*(?:number|no\.?)\s*\|+.*description",
                        block.rows[0].text,
                        IGNORECASE,
                    )
                )
            ):
                return start, _LinkedItem(
                    entry.part, entry.item, entry.heading, entry.anchor, True
                )
            if block.is_table or len(text) > 150:
                break
        return None

    def _count_contents_items(self, block: ParsedBlock, *, form_type: str) -> int:
        """Recognise distinct Item entries with a page number in the final column."""
        items: set[str] = set()
        for row in block.rows:
            label, separator, page = row.text.rpartition("|")
            if separator and page.strip().isdecimal():
                match = self._item_heading_match(label, form_type=form_type)
                if match is not None:
                    items.add(match.group(1).upper())
        return len(items)

    def _is_continued_item_heading(self, text: str, *, form_type: str) -> bool:
        """Return whether a repeated page header names a continued SEC Item."""

        return (
            self._item_heading_match(text, form_type=form_type) is not None
            and self._CONTINUED_HEADING.search(text) is not None
        )

    def _item_heading_match(self, text: str, *, form_type: str) -> Match[str] | None:
        """Match the Item grammar applicable to one supported SEC form."""

        if form_type == "10-Q":
            return self._QUARTERLY_ITEM.match(text)
        if form_type == "8-K":
            return self._EIGHT_K_ITEM_HEADING.match(text)
        return self._ITEM_HEADING.match(text)

    @staticmethod
    def _section_path(*, part: str | None, item: str) -> str:
        """Return the stable structural path for an observed Item."""

        item_path = f"item_{item.lower()}"
        return f"part_{part.lower()}_{item_path}" if part is not None else item_path


def filing_parser_for_policy(policy_id: str, version: str) -> SecFilingHtmlParser:
    """Return the parser a chunking policy requires.

    Raises:
        RetiredSecParserError: The policy requires a retired parser release.
    """
    expected_filing_parser_version(policy_id, version)
    return SecFilingHtmlParser()
