from hashlib import sha256

import pytest

from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser
from app.services.documents.sec_edgar.filing_display import project_filing_tables
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy
_APPLE_TABLE = """
<h2>Item 7. Management’s Discussion and Analysis</h2>
<p>Net sales by category for 2026, 2025 and 2024 (dollars in millions):</p>
<table>
<tr><td/><td/><td/><td/><td/><td/><td/><td/></tr>
<tr><td/><td colspan="2"><b>2026</b></td><td><b>Change</b></td>
    <td><b>2025</b></td><td><b>Change</b></td><td><b>2024</b></td></tr>
<tr><td>iPhone</td><td>$</td><td>254,098</td><td>21%</td><td>209,586</td>
    <td>4%</td><td>201,183</td></tr>
<tr><td>Mac</td><td colspan="2">37,929</td><td>13%</td><td>33,708</td>
    <td>12%</td><td>29,984</td></tr>
<tr><td>Wearables, Home and Accessories</td><td colspan="2">35,577</td>
    <td>—%</td><td>35,686</td><td>(4)%</td><td>37,005</td></tr>
</table>
<p>(1) See Note 2.</p>
"""


def test_project_saved_apple_style_table_with_currency_and_signed_change_cells():
    html = _APPLE_TABLE.encode()
    section = SecFilingHtmlParser().parse(_APPLE_TABLE, form_type="10-K").sections[0]
    chunk = section.text

    tables = project_filing_tables(
        chunking_policy=CHUNKING_POLICY,
        saved_html=html,
        document_sha256=sha256(html).hexdigest(),
        form_type="10-K",
        section_path=section.path,
        chunk_start=0,
        chunk_content=chunk,
        chunk_sha256=sha256(chunk.encode()).hexdigest(),
    )

    (table,) = tables
    assert table.caption is not None
    assert chunk[table.caption.start : table.caption.end] == (
        "Net sales by category for 2026, 2025 and 2024 (dollars in millions):"
    )
    assert table.header_rows == 1
    assert tuple(cell.text for cell in table.rows[0]) == (
        "",
        "2026",
        "Change",
        "2025",
        "Change",
        "2024",
    )
    assert table.rows[0][1].colspan == 2
    assert tuple(cell.text for cell in table.rows[1]) == (
        "iPhone",
        "$",
        "254,098",
        "21%",
        "209,586",
        "4%",
        "201,183",
    )
    assert tuple(cell.text for cell in table.rows[3])[2:5] == ("—%", "35,686", "(4)%")
    assert all(
        chunk[cell.start : cell.end] == cell.text
        for row in table.rows
        for cell in row
        if cell.start is not None and cell.end is not None
    )
    assert chunk[table.end :].strip() == "(1) See Note 2."


def test_project_table_omits_table_when_saved_chunk_contains_only_part_of_it():
    html = _APPLE_TABLE.encode()
    section = SecFilingHtmlParser().parse(_APPLE_TABLE, form_type="10-K").sections[0]
    start = section.text.index("iPhone")
    chunk = section.text[start:]

    tables = project_filing_tables(
        chunking_policy=CHUNKING_POLICY,
        saved_html=html,
        document_sha256=sha256(html).hexdigest(),
        form_type="10-K",
        section_path=section.path,
        chunk_start=start,
        chunk_content=chunk,
        chunk_sha256=sha256(chunk.encode()).hexdigest(),
    )

    assert tables == ()


@pytest.mark.parametrize("position", ["in_chunk", "wrapper", "before_chunk"])
def test_qualified_units_stay_with_table_and_explicit_headers_exclude_bold_data(
    position,
):
    units = "(in millions, except per share amounts)"
    # Ford places a styled span before a table inside one wrapper div. The
    # original chunk contains the table, while the wrapper text is omitted.
    before = (
        f"<div><span style='font-weight:bold'>{units}</span>"
        if position == "wrapper"
        else f"<p>{units}</p>"
    )
    after = "</div>" if position == "wrapper" else ""
    html = (
        f"<h2>Item 1. Business</h2>{before}<table>"
        "<thead><tr><th>Revenue</th><th>2025</th></tr></thead>"
        "<tbody><tr><td><b>Total revenue</b></td><td><b>100</b></td></tr></tbody>"
        f"</table>{after}"
    )
    section = SecFilingHtmlParser().parse(html, form_type="10-K").sections[0]
    start = section.text.index("Revenue") if position == "before_chunk" else 0
    chunk = section.text[start:]

    (table,) = project_filing_tables(
        chunking_policy=CHUNKING_POLICY,
        saved_html=html.encode(),
        document_sha256=sha256(html.encode()).hexdigest(),
        form_type="10-K",
        section_path=section.path,
        chunk_start=start,
        chunk_content=chunk,
        chunk_sha256=sha256(chunk.encode()).hexdigest(),
    )

    assert table.header_rows == 1
    assert all(not cell.header for cell in table.rows[1])
    if position != "in_chunk":
        assert units not in chunk
        assert table.source_units == units
        assert table.caption is None
    else:
        assert table.source_units is None
        assert table.caption is not None
        assert chunk[table.caption.start : table.caption.end] == units
