"""Body boundaries and shared disclosures under the versioned SEC parser."""

import pytest

from evaluation.sec_parser.score import evaluate
from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)


def parse(html: str, form: str):
    return SecFilingHtmlParser().parse(html, form_type=form)


def test_annual_body_headings_exclude_navigation_and_prose():
    html = """
    <p>Table of Contents</p>
    <table><tr><td>Item 1.</td><td>Business</td><td>4</td></tr></table>
    <p>Cover page</p><p id="business">ITEM 1 — BUSINESS</p><p>We manufacture servers.</p>
    <p>Item 3 is incorporated by reference.</p><p>Item 3 contains further information.</p>
    <table><tr><td>Item 2</td><td>Aluminium inventory</td></tr></table>
    <table><tr><td>Item 2.</td><td>Quantity</td><td>12</td></tr></table>
    <p id="risks">Item 1A. Risk Factors</p><p>Demand varies.</p>"""
    document = parse(html, "10-K")
    assert [s.path for s in document.sections] == ["item_1", "item_1a"]
    business, risks = document.sections
    assert business.source_anchor == "business"
    assert "We manufacture servers." in business.text
    assert "Item 3 is incorporated by reference." in business.text
    assert "Quantity" in business.text
    assert "Cover page" not in business.text
    assert risks.text == "Demand varies."


def test_layout_heading_and_lettered_subsections_keep_distinct_body_passages():
    html = """
    <table id="earnings"><tr><td>Item 2.02</td><td>Results of Operations</td></tr></table>
    <p>Sales grew.</p><p>Item 5.02 Departure of Directors can be found on our website.</p>
    <p>Item 5.02 Departure of Directors</p>
    <table><tr><td>Item 5.02 (a)</td><td>Resignation</td></tr></table>
    <p>The director resigned.</p><p>Item 5.02 (b) Appointment</p><p>A successor joined.</p>
    <table><tr><td>Item 9.01</td><td>Financial Statements and Exhibits</td></tr></table>
    <p>Exhibit index.</p>"""
    document = parse(html, "8-K")
    assert [s.path for s in document.sections] == [
        "item_2.02",
        "item_5.02",
        "item_9.01",
    ]
    earnings, directors, exhibits = document.sections
    assert earnings.source_anchor == "earnings"
    assert earnings.text.startswith("Sales grew.")
    assert "can be found on our website" in earnings.text
    assert "The director resigned." in directors.text
    assert "A successor joined." in directors.text
    assert exhibits.text == "Exhibit index."


@pytest.mark.parametrize(
    "headers",
    [
        '<p id="a">Item 2.02 Results of Operations</p><p id="b">Item 7.01 Regulation FD Disclosure</p>',
        '<p id="a">Items 2.02 and 7.01</p>',
        '<p id="a">Item 2.02 Results of Operations or Item 7.01 Regulation FD Disclosure</p>',
    ],
)
def test_joint_current_report_items_share_source_blocks_until_next_item(headers):
    html = (
        headers
        + "<p>We announced results.</p><p>Item 9.01 Financial Statements and Exhibits</p><p>Press release attached.</p>"
    )
    sections = parse(html, "8-K").sections
    assert [(s.path, s.text) for s in sections] == [
        ("item_2.02", "We announced results."),
        ("item_7.01", "We announced results."),
        ("item_9.01", "Press release attached."),
    ]
    assert sections[0].source_anchor == "a"
    assert sections[1].source_anchor == ("b" if 'id="b"' in headers else "a")


def test_reopened_item_after_shared_text_receives_its_own_remaining_disclosure():
    html = """
    <p>Item 2.02 Results of operations</p><p>Item 7.01 Regulation FD Disclosure</p>
    <p>Joint disclosure.</p><p>Item 7.01 Regulation FD Disclosure</p>
    <p>Additional forecast.</p><p>Item 9.01 Financial Statements and Exhibits</p><p>Exhibit list.</p>"""
    assert [(s.item, s.text) for s in parse(html, "8-K").sections] == [
        ("2.02", "Joint disclosure."),
        ("7.01", "Joint disclosure.\nAdditional forecast."),
        ("9.01", "Exhibit list."),
    ]


def test_plain_number_can_take_its_caption_from_the_following_paragraph():
    html = "<p>Item 7.</p><p>MANAGEMENT’S DISCUSSION AND ANALYSIS OF</p><p>FINANCIAL CONDITION AND RESULTS OF OPERATIONS</p><p>Sales increased.</p>"
    [section] = parse(html, "10-K").sections
    assert section.item == "7"
    assert section.text.endswith("Sales increased.")


def test_alphabet_lettered_heading_opens_the_parent_item_and_yields_a_citable_passage():
    # Source excerpt from Alphabet's 8-K, accession 0001652044-26-000059.
    html = b"""<div style="-sec-extract:summary"><span style="font-weight:700">Item 5.02(c) Appointment of Principal Officer</span></div>
    <div><span><br/></span></div><div style="text-indent:36pt"><span>On June 5, 2026, Alphabet Inc. (&#8220;Alphabet&#8221;) announced the appointment of Marsida Saraci, Vice President and Controller, as its Principal Accounting Officer, effective immediately.</span></div>"""

    result = evaluate(
        html,
        "8-K",
        CURRENT_SEC_PARSER_RELEASE.policy,
        {"item_5.02": ["announced the appointment of Marsida Saraci"]},
        expected=["item_5.02"],
        ordered=True,
    )

    assert result["paths"] == ["item_5.02"]
    assert (
        result["placed_probes"] == result["offsets_verified"] == result["chunks"] == 1
    )


def test_unfamiliar_captions_open_items_and_repeated_subsections_remain_in_the_body():
    html = """
    <p>Table of Contents</p><table><tr><td>Item 8.01</td><td>Upcoming milestone</td></tr></table>
    <p>Cover information.</p>
    <p>Item 5.02(c) Leadership transition</p><p>A new officer joined.</p>
    <table><tr><td>Item 5.02 (d)</td><td>Board membership</td></tr></table>
    <p>A director joined.</p><p>Item 8.01 contains further information.</p>
    <p>Item 8.01 addresses this transaction.</p><p>The board approved it.</p>
    <table><tr><td>Item 8.01</td><td>Upcoming milestone</td></tr></table>
    <p>Delivery starts in May.</p>"""

    officers, events = parse(html, "8-K").sections

    assert (officers.path, officers.heading) == (
        "item_5.02",
        "Item 5.02(c) Leadership transition",
    )
    assert officers.text.splitlines() == [
        "A new officer joined.",
        "Item 5.02 (d) | Board membership",
        "A director joined.",
        "Item 8.01 contains further information.",
        "Item 8.01 addresses this transaction.",
        "The board approved it.",
    ]
    assert (events.path, events.text) == ("item_8.01", "Delivery starts in May.")


def test_adjacent_html_spans_can_join_the_item_number_to_its_caption():
    html = """
    <p><b>Item 2.02</b><b>Results of Operations and Financial Condition.</b></p>
    <p>Revenue increased.</p>"""

    [section] = parse(html, "8-K").sections

    assert (section.path, section.text) == ("item_2.02", "Revenue increased.")
