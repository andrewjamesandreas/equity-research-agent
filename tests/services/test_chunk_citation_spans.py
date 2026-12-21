"""Exact structural ranges projected onto immutable filing chunk text."""

from hashlib import sha256
from pathlib import Path

import pytest

from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser
from app.services.documents.sec_edgar.chunk_citation_spans import (
    ChunkCitationSpans,
    SpanPreparationError,
    parse_verified_filing,
    project_verified_chunk,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy
HTML = b"""<h1>Item 1. Business</h1><p>Values in millions.</p>
<table><tr><th>Year</th><th>Value</th></tr><tr><td>2025</td><td>12.3</td></tr>
<tr><td>2024</td><td>10.1</td></tr></table><p>(a) Unaudited.</p>
<p>(b) Rounded.</p><p>Amounts exclude affiliates.</p>"""
TEXT = SecFilingHtmlParser().parse(HTML.decode(), form_type="10-K").sections[0].text


def _project_chunk(
    *, saved_html, chunking_policy, document_sha256, form_type, **chunk
) -> ChunkCitationSpans:
    """Project one chunk through the production parse-then-project path."""
    filing = parse_verified_filing(
        saved_html=saved_html,
        chunking_policy=chunking_policy,
        document_sha256=document_sha256,
        form_type=form_type,
    )
    return project_verified_chunk(filing, **chunk)


def project(*, html: bytes = HTML, content: str = TEXT, start: int = 0):
    return _project_chunk(
        chunking_policy=CHUNKING_POLICY,
        saved_html=html,
        document_sha256=sha256(HTML).hexdigest(),
        form_type="10-K",
        section_path="item_1",
        chunk_start=start,
        chunk_content=content,
        chunk_sha256=sha256(content.encode()).hexdigest(),
    )


def test_saved_table_structure_projects_exact_rows_and_context():
    citation_spans = project()

    assert [(span.kind, span.text) for span in citation_spans.spans] == [
        ("unit", "Values in millions."),
        ("table_header", "Year | Value"),
        ("table_row", "2025 | 12.3"),
        ("table_row", "2024 | 10.1"),
        ("footnote", "(a) Unaudited."),
        ("footnote", "(b) Rounded."),
        ("nearby_text", "Amounts exclude affiliates."),
    ]
    assert all(
        TEXT[span.start : span.end] == span.text for span in citation_spans.spans
    )
    assert {span.table_index for span in citation_spans.spans} == {0}
    assert [TEXT[item.start : item.end] for item in citation_spans.table_ranges] == [
        "Year | Value | 2025 | 12.3 | 2024 | 10.1"
    ]


def test_chunk_edge_exposes_a_fragment_without_inventing_a_row():
    start = TEXT.index("12.3")
    citation_spans = project(content=TEXT[start : start + 3], start=start)

    assert [(span.kind, span.text) for span in citation_spans.spans] == [
        ("table_fragment", "12.")
    ]


def test_caption_and_mixed_cells_keep_their_original_row_identity():
    html = b"<h1>Item 1. Business</h1><table><caption>Same | 12</caption><tr><th>Same</th><td>12</td></tr></table>"
    section = SecFilingHtmlParser().parse(html.decode(), form_type="10-K").sections[0]

    citation_spans = _project_chunk(
        chunking_policy=CHUNKING_POLICY,
        saved_html=html,
        document_sha256=sha256(html).hexdigest(),
        form_type="10-K",
        section_path=section.path,
        chunk_start=0,
        chunk_content=section.text,
        chunk_sha256=sha256(section.text.encode()).hexdigest(),
    )

    assert [(span.kind, span.start, span.text) for span in citation_spans.spans] == [
        ("table_row", section.text.rfind("Same | 12"), "Same | 12")
    ]


def test_nested_table_has_explicit_preparation_failure():
    html = b"<h1>Item 1. Business</h1><table><tr><td>Outer<table><tr><td>Inner</td></tr></table></td></tr></table>"
    section = SecFilingHtmlParser().parse(html.decode(), form_type="10-K").sections[0]

    with pytest.raises(SpanPreparationError, match="Table structure"):
        _project_chunk(
            chunking_policy=CHUNKING_POLICY,
            saved_html=html,
            document_sha256=sha256(html).hexdigest(),
            form_type="10-K",
            section_path=section.path,
            chunk_start=0,
            chunk_content=section.text,
            chunk_sha256=sha256(section.text.encode()).hexdigest(),
        )


@pytest.mark.parametrize("select_invalid_table", [False, True])
def test_unprojectable_table_blocks_only_the_selected_table(select_invalid_table):
    html = b"""<h1>Item 1. Business</h1>
<table><caption>Outside row</caption></table>
<p>Selected context.</p><table><tr><td>Kept</td><td>12</td></tr></table>"""
    section = SecFilingHtmlParser().parse(html.decode(), form_type="10-K").sections[0]
    content = "Outside row" if select_invalid_table else "Kept | 12"
    arguments = {
        "chunking_policy": CHUNKING_POLICY,
        "saved_html": html,
        "document_sha256": sha256(html).hexdigest(),
        "form_type": "10-K",
        "section_path": section.path,
        "chunk_start": section.text.index(content),
        "chunk_content": content,
        "chunk_sha256": sha256(content.encode()).hexdigest(),
    }

    if select_invalid_table:
        with pytest.raises(
            SpanPreparationError, match="Table structure cannot be projected"
        ):
            _project_chunk(**arguments)
    else:
        citation_spans = _project_chunk(**arguments)

        assert [
            (span.kind, span.text, span.table_index) for span in citation_spans.spans
        ] == [("table_row", "Kept | 12", 1)]
        assert [(span.start, span.end) for span in citation_spans.spans] == [(0, 9)]


def test_saved_10q_table_row_maps_to_original_chunk_text():
    folder = Path(__file__).parents[1] / "fixtures/sec_edgar/0001604028-26-000037"
    raw = (folder / "wms-20260630.htm").read_bytes()
    saved_sha256 = sha256(raw).hexdigest()
    section = next(
        section
        for section in SecFilingHtmlParser()
        .parse(raw.decode("utf-8"), form_type="10-Q")
        .sections
        if section.path == "part_i_item_1"
    )

    citation_spans = _project_chunk(
        chunking_policy=CHUNKING_POLICY,
        saved_html=raw,
        document_sha256=saved_sha256,
        form_type="10-Q",
        section_path=section.path,
        chunk_start=0,
        chunk_content=section.text,
        chunk_sha256=sha256(section.text.encode()).hexdigest(),
    )
    assert [
        (span.kind, span.text)
        for span in citation_spans.spans
        if span.kind == "table_row"
    ] == [("table_row", "Cash and cash equivalents | 154,533")]


@pytest.mark.parametrize(
    "change",
    [
        {"html": b"<p>unsaved</p>"},
        {"content": TEXT.replace("12.3", "99.9")},
    ],
)
def test_projection_rejects_changed_saved_evidence(change):
    with pytest.raises(SpanPreparationError):
        project(**change)


def test_saved_policy_resolves_the_row_at_its_section_offset():
    html = (
        b"<h2>Part II</h2><h2>Item 1. Legal Proceedings</h2><p>Pending.</p>"
        b"<p>Item 5. Other Information</p><table><tr><td>Votes</td><td>20</td></tr></table>"
    )
    content = "Votes | 20"

    citation_spans = _project_chunk(
        saved_html=html,
        chunking_policy=CHUNKING_POLICY,
        document_sha256=sha256(html).hexdigest(),
        form_type="10-Q",
        section_path="part_ii_item_5",
        chunk_start=0,
        chunk_content=content,
        chunk_sha256=sha256(content.encode()).hexdigest(),
    )

    assert [
        (span.kind, span.start, span.end, span.text) for span in citation_spans.spans
    ] == [("table_row", 0, len(content), content)]


@pytest.mark.parametrize("path", ["item_7.01", "item_2.02"])
def test_joint_disclosure_table_resolves_under_each_item(path):
    raw = (
        b"<h2>Item 2.02 Results of Operations</h2><h2>Item 7.01 Regulation FD Disclosure</h2>"
        b"<table><tr><td>Sales</td><td>25</td></tr></table>"
    )
    text = "Sales | 25"
    citation_spans = _project_chunk(
        chunking_policy=CHUNKING_POLICY,
        saved_html=raw,
        document_sha256=sha256(raw).hexdigest(),
        form_type="8-K",
        section_path=path,
        chunk_start=0,
        chunk_content=text,
        chunk_sha256=sha256(text.encode()).hexdigest(),
    )
    assert [
        (span.kind, span.start, span.end, span.text) for span in citation_spans.spans
    ] == [("table_row", 0, len(text), text)]
