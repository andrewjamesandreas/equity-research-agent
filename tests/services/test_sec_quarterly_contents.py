"""Recover missing quarterly Items through the same parser used for saved citations."""

import pytest

from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser


FILING = """
<p>Table of Contents</p><table>
<tr><td>Part I. Financial Information</td></tr>
<tr><td>Item 1.</td><td><a href="#statements">Financial Statements (Unaudited)</a></td></tr>
<tr><td>Item 2.</td><td><a href="#analysis">Management's Discussion and Analysis</a></td></tr>
</table>
<h2>Part I. Financial Information</h2>
<a name="statements"></a><p>Condensed Balance Sheets</p>
<table><tr><td>Cash and cash equivalents</td><td>8,400</td></tr></table>
<h2 id="analysis">Item 2. Management's Discussion and Analysis of Financial Condition and Results of Operations</h2>
<p>Sales rose during the quarter.</p>
"""


def test_links_recover_missing_item_and_replay_the_same_table_for_citations():
    parser = SecFilingHtmlParser()
    parsed = parser.parse(FILING, form_type="10-Q")
    replay = parser.parse(FILING, form_type="10-Q", capture_table_cells=True)

    assert [section.path for section in parsed.sections] == [
        "part_i_item_1",
        "part_i_item_2",
    ]
    statements, analysis = parsed.sections
    assert statements.source_anchor == "statements"
    assert "Cash and cash equivalents" in statements.text
    assert analysis.source_anchor == "analysis"
    assert analysis.text == "Sales rose during the quarter."
    assert replay.sections[0].text == statements.text
    assert (
        replay.sections[0].blocks[-1].rows[0].cells[0].text
        == "Cash and cash equivalents"
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ('href="#statements"', 'href="other.htm#statements"'),
        ('name="statements"', 'name="missing"'),
        (
            '<a name="statements"></a>',
            '<a id="statements"></a><a name="statements"></a>',
        ),
        ('href="#statements"', 'href="#analysis"'),
        ('href="#statements"', 'href="#toc"'),
        (
            "</a></td></tr>\n<tr><td>Item 2.",
            '</a><a href="#elsewhere">3</a></td></tr>\n<tr><td>Item 2.',
        ),
    ],
)
def test_ambiguous_or_missing_targets_preserve_body_outline(old, new):
    assert old in FILING
    html = FILING.replace(
        "<p>Table of Contents", '<p id="toc">Table of Contents'
    ).replace(old, new)
    parsed = SecFilingHtmlParser().parse(html, form_type="10-Q")
    assert [s.path for s in parsed.sections] == ["part_i_item_2"]


@pytest.mark.parametrize(
    "prose",
    [
        "Item 1 is incorporated by reference in the annual report.",
        "Item 1. Financial Statements are incorporated by reference elsewhere.",
        "See our balance sheets in the annual report.",
    ],
)
def test_link_to_a_prose_reference_does_not_create_an_item(prose):
    html = FILING.replace("Condensed Balance Sheets", prose)
    parsed = SecFilingHtmlParser().parse(html, form_type="10-Q")
    assert [s.path for s in parsed.sections] == ["part_i_item_2"]


def test_misdirected_link_cannot_relabel_an_existing_part_ii_section():
    html = (
        FILING[: FILING.index("<h2>")]
        + """
    <h2>Part II. Other Information</h2><h2 id="statements">Item 1. Legal Proceedings</h2>
    <p>Litigation disclosures.</p><h2 id="analysis">Item 1A. Risk Factors</h2><p>Risk disclosures.</p>
    """
    )
    parsed = SecFilingHtmlParser().parse(html, form_type="10-Q")
    assert [(s.path, s.source_anchor, s.text) for s in parsed.sections] == [
        ("part_ii_item_1", "statements", "Litigation disclosures."),
        ("part_ii_item_1a", "analysis", "Risk disclosures."),
    ]


def test_linked_cisco_caption_starts_item_1_at_the_body_heading():
    html = FILING.replace(
        '<a name="statements"></a><p>Condensed Balance Sheets</p>',
        '<div id="statements"></div><table><tr><td>Item 1.</td>'
        "<td>Financial Statements (Unaudited)</td></tr></table><p>CISCO SYSTEMS, INC.</p>",
    )
    corrected = SecFilingHtmlParser().parse(html, form_type="10-Q")
    assert corrected.sections[0].path == "part_i_item_1"
    assert (
        corrected.sections[0].text
        == "CISCO SYSTEMS, INC.\nCash and cash equivalents | 8,400"
    )
    assert corrected.sections[1].path == "part_i_item_2"
