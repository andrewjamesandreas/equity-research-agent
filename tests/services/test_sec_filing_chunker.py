"""Unit tests for SEC Filing Document parsing and chunking."""

from datetime import date
import pytest
import tiktoken

from app.services.documents.sec_edgar.chunker import (
    ChunkingContext,
    SecDocumentChunker,
)
from app.services.documents.sec_edgar.filing_parsers import (
    SecFilingHtmlParser,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    ChunkingPolicy,
    ChunkingStrategy,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy


def test_document_chunker_prefers_block_boundaries_and_overlaps_within_item() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <h1 id="item-1">Item 1. Business</h1>
        <p>one two</p><p>three four</p>
        """,
        form_type="10-K",
    )
    policy = ChunkingPolicy(
        policy_id="test",
        version="v1",
        strategy=ChunkingStrategy.DOCUMENT,
        max_tokens=3,
        overlap_tokens=1,
    )

    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(
            document_id=1,
            document_sha256="a" * 64,
            filing_report_date=date(2024, 12, 28),
        ),
        policy=policy,
    )

    assert [chunk.chunk_payload.chunk_content for chunk in chunks] == [
        "one two",
        " two\nthree",
        "three four",
    ]
    assert [chunk.chunk_metadata.section_path for chunk in chunks] == [
        "item_1",
        "item_1",
        "item_1",
    ]
    encoding = tiktoken.get_encoding(policy.tokenizer)
    assert all(
        len(encoding.encode(chunk.chunk_payload.chunk_content)) <= policy.max_tokens
        for chunk in chunks
    )
    assert (
        len(encoding.encode(chunks[-1].chunk_payload.chunk_content)) < policy.max_tokens
    )


def test_document_chunker_prefers_paragraph_heading_list_and_table_boundaries() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <h1>Item 1. Business</h1>
        <p>Revenue growth</p><h2>Outlook</h2><li>Margin expansion</li>
        <table><tr><td>Cash</td><td>100</td></tr></table>
        """,
        form_type="10-K",
    )
    policy = ChunkingPolicy(
        policy_id="test",
        version="v1",
        strategy=ChunkingStrategy.DOCUMENT,
        tokenizer="cl100k_base",
        max_tokens=5,
        overlap_tokens=0,
    )
    section = document.sections[0]
    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(1, "a" * 64, None),
        policy=policy,
    )
    encoding = tiktoken.get_encoding(policy.tokenizer)
    block_ends = set()
    offset = 0
    for block in section.blocks:
        offset += len(block.text)
        block_ends.add(offset)
        offset += 1

    assert {block.kind for block in section.blocks} == {
        "paragraph",
        "heading",
        "list_item",
        "table",
    }
    assert all(chunk.chunk_metadata.end_offset in block_ends for chunk in chunks)
    assert all(
        len(encoding.encode(chunk.chunk_payload.chunk_content)) <= policy.max_tokens
        for chunk in chunks
    )


def test_document_chunking_policy_uses_cl100k_base_and_validates_token_limits() -> None:
    assert CHUNKING_POLICY.tokenizer == "cl100k_base"

    with pytest.raises(ValueError, match="max_tokens"):
        ChunkingPolicy(
            policy_id="test",
            version="v1",
            strategy=ChunkingStrategy.DOCUMENT,
            tokenizer="cl100k_base",
            max_tokens=0,
            overlap_tokens=0,
        )
    with pytest.raises(ValueError, match="overlap_tokens"):
        ChunkingPolicy(
            policy_id="test",
            version="v1",
            strategy=ChunkingStrategy.DOCUMENT,
            tokenizer="cl100k_base",
            max_tokens=4,
            overlap_tokens=4,
        )


def test_document_chunker_enforces_token_counts_offsets_and_maximal_overlap() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <h1>Item 1. Business</h1>
        <p>Revenue grew 12.5%, despite FX.</p>
        <p>Visit https://example.com/α for details.</p>
        <p>Résumé: café — €100.</p>
        """,
        form_type="10-K",
    )
    policy = ChunkingPolicy(
        policy_id="test",
        version="v1",
        strategy=ChunkingStrategy.DOCUMENT,
        tokenizer="cl100k_base",
        max_tokens=10,
        overlap_tokens=3,
    )
    section = document.sections[0]
    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(1, "a" * 64, None),
        policy=policy,
    )
    encoding = tiktoken.get_encoding(policy.tokenizer)

    assert len(chunks) > 1
    assert all(
        len(encoding.encode(chunk.chunk_payload.chunk_content)) <= policy.max_tokens
        for chunk in chunks
    )
    assert all(
        section.text[
            chunk.chunk_metadata.start_offset : chunk.chunk_metadata.end_offset
        ]
        == chunk.chunk_payload.chunk_content
        for chunk in chunks
    )
    for previous, current in zip(chunks[:-1], chunks[1:], strict=True):
        overlap = section.text[
            current.chunk_metadata.start_offset : previous.chunk_metadata.end_offset
        ]
        assert (
            overlap
            == previous.chunk_payload.chunk_content[
                current.chunk_metadata.start_offset
                - previous.chunk_metadata.start_offset :
            ]
        )
        assert len(encoding.encode(overlap)) <= policy.overlap_tokens
        assert not any(
            len(
                encoding.encode(
                    section.text[offset : previous.chunk_metadata.end_offset]
                )
            )
            <= policy.overlap_tokens
            for offset in range(
                previous.chunk_metadata.start_offset,
                current.chunk_metadata.start_offset,
            )
        )


def test_document_chunker_splits_one_oversized_unicode_block_within_token_limit() -> (
    None
):
    oversized_block = "東京市場の売上高は€100,000でした。" * 12
    document = SecFilingHtmlParser().parse(
        f"<h1>Item 1. Business</h1><p>{oversized_block}</p>", form_type="10-K"
    )
    policy = ChunkingPolicy(
        policy_id="test",
        version="v1",
        strategy=ChunkingStrategy.DOCUMENT,
        tokenizer="cl100k_base",
        max_tokens=12,
        overlap_tokens=2,
    )
    section = document.sections[0]
    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(1, "a" * 64, None),
        policy=policy,
    )
    encoding = tiktoken.get_encoding(policy.tokenizer)

    assert len(chunks) > 1
    assert all(
        len(encoding.encode(chunk.chunk_payload.chunk_content)) <= policy.max_tokens
        for chunk in chunks
    )
    assert all(
        section.text[
            chunk.chunk_metadata.start_offset : chunk.chunk_metadata.end_offset
        ]
        == chunk.chunk_payload.chunk_content
        for chunk in chunks
    )


def test_chunk_id_changes_when_chunk_content_changes_at_the_same_boundary() -> None:
    policy = ChunkingPolicy(
        policy_id="test",
        version="v1",
        strategy=ChunkingStrategy.DOCUMENT,
        max_tokens=10,
        overlap_tokens=0,
    )
    context = ChunkingContext(
        document_id=1,
        document_sha256="a" * 64,
        filing_report_date=date(2024, 12, 28),
    )
    original = SecDocumentChunker().chunk(
        SecFilingHtmlParser().parse(
            "<h1>Item 1. Business</h1><p>Original evidence.</p>",
            form_type="10-K",
        ),
        context=context,
        policy=policy,
    )
    corrected = SecDocumentChunker().chunk(
        SecFilingHtmlParser().parse(
            "<h1>Item 1. Business</h1><p>Corrected evidence.</p>",
            form_type="10-K",
        ),
        context=context,
        policy=policy,
    )

    assert original[0].chunk_payload.chunk_id != corrected[0].chunk_payload.chunk_id


def test_parser_ignores_table_of_contents_items_and_preserves_nested_table_text() -> (
    None
):
    document = SecFilingHtmlParser().parse(
        """
        <table><tr><td>Item 1. Business</td></tr></table>
        <h1 id="item-1">Item 1. Business</h1>
        <p>Operating narrative.</p>
        <table><tr><td><div>Revenue</div></td><td><div>100</div></td></tr></table>
        """,
        form_type="10-K",
    )

    assert len(document.sections) == 1
    assert document.sections[0].path == "item_1"
    assert [block.text for block in document.sections[0].blocks] == [
        "Operating narrative.",
        "Revenue | 100",
    ]


def test_quarterly_contents_count_is_measured_independently_of_recovered_sections() -> (
    None
):
    html = """
        <p>Table of Contents</p>
        <table>
          <tr><td>Item 1. Financial Statements</td><td>2</td></tr>
          <tr><td>Item 2. Management Discussion</td><td>5</td></tr>
        </table>
        <h2>Part I</h2>
        <h3>Item 1. Financial Statements</h3><p>Balance sheet.</p>
        <h3>Item 2. Management Discussion</h3><p>Operating results.</p>
    """

    document = SecFilingHtmlParser().parse(html, form_type="10-Q")

    assert document.largest_contents_table_item_count == 2
    assert [section.path for section in document.sections] == [
        "part_i_item_1",
        "part_i_item_2",
    ]


def test_parser_recognises_styled_item_heading_without_an_anchor() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <div id="toc-item-1">Item 1. Business</div>
        <div style="font-weight: bold">Item 1. Business</div>
        <p>Operating narrative.</p>
        """,
        form_type="10-K",
    )

    assert [section.path for section in document.sections] == ["item_1"]
    assert document.sections[0].source_anchor is None
    assert document.sections[0].text == "Operating narrative."


def test_parser_keeps_continuation_headers_out_of_the_section_content() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <h1>Item 1A. Risk Factors</h1>
        <p>First risk disclosure.</p>
        <h2>Item 1A. Risk Factors (Continued)</h2>
        <p>Second risk disclosure.</p>
        <h1>Item 2. Properties</h1>
        <p>Property disclosure.</p>
        """,
        form_type="10-K",
    )

    assert [section.path for section in document.sections] == ["item_1a", "item_2"]
    assert (
        document.sections[0].text == "First risk disclosure.\nSecond risk disclosure."
    )


def test_parser_distinguishes_repeated_10q_items_by_part_and_keeps_unknown_items() -> (
    None
):
    document = SecFilingHtmlParser().parse(
        """
        <h1 id="part-i">PART I. FINANCIAL INFORMATION</h1>
        <h2 id="part-i-item-1">Item 1. Financial Statements</h2>
        <p>Part I financial statement narrative.</p>
        <h1 id="part-ii">PART II. OTHER INFORMATION</h1>
        <h2 id="part-ii-item-1">Item 1. Legal Proceedings</h2>
        <p>Part II legal proceeding narrative.</p>
        <h2 id="part-ii-item-7">Item 7. Unmapped disclosure</h2>
        <p>Observed but unmapped disclosure.</p>
        """,
        form_type="10-Q",
    )

    assert [section.path for section in document.sections] == [
        "part_i_item_1",
        "part_ii_item_1",
        "part_ii_item_7",
    ]
    assert [section.filing_section.value for section in document.sections] == [
        "financial_statements",
        "legal_proceedings",
        "unknown",
    ]
    assert [section.text for section in document.sections] == [
        "Part I financial statement narrative.",
        "Part II legal proceeding narrative.",
        "Observed but unmapped disclosure.",
    ]

    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(1, "a" * 64, None),
        policy=CHUNKING_POLICY,
    )
    assert [chunk.chunk_metadata.part for chunk in chunks] == ["I", "II", "II"]
    assert [chunk.chunk_metadata.item for chunk in chunks] == ["1", "1", "7"]


def test_item_numbered_inventory_table_remains_in_the_filing_body() -> None:
    document = SecFilingHtmlParser().parse(
        """
        <h2>Item 1. Business</h2>
        <p>Inventory by model:</p>
        <table>
          <tr><th>Model</th><th>Units</th></tr>
          <tr><td>Item 100A</td><td>87</td></tr>
          <tr><td>Item 200B</td><td>59</td></tr>
        </table>
        """,
        form_type="10-K",
    )

    (section,) = document.sections
    assert section.path == "item_1"
    assert "Item 100A | 87" in section.text
    assert "Item 200B | 59" in section.text


def test_quarterly_layout_headings_exclude_navigation_prose_and_data_rows() -> None:
    html = """
    <p>PART II — OTHER INFORMATION</p>
    <table><tr><td>Item 5.</td><td>Other Information</td><td>77</td></tr></table>
    <p>Page 77 in the table of contents.</p>
    <table><tr><td>Item 5.</td><td>Other Information</td></tr></table>
    <p style="font-weight:700">Item 6. Exhibits are cross-referenced below.</p>
    <p style="font-weight:700">Item 6. Exhibits ........ 78</p>
    <p style="font-weight:bold">Item 6. Exhibits 78</p>
    <p>Source passage still belonging to Other Information.</p>
    <table style="font-weight:700"><tr><td>Item 6.</td><td>100</td></tr></table>
    <table style="font-weight:700">
      <tr><td>Item 7.</td></tr><tr><td>Unmapped disclosure</td></tr>
    </table>
    <p>Custom item text.</p>
    """

    document = SecFilingHtmlParser().parse(html, form_type="10-Q")

    assert [section.path for section in document.sections] == [
        "part_ii_item_5",
        "part_ii_item_7",
    ]
    assert document.sections[0].text == (
        "Item 6. Exhibits are cross-referenced below.\nItem 6. Exhibits ........ 78\n"
        "Item 6. Exhibits 78\nSource passage still belonging to Other Information.\nItem 6. | 100"
    )
    assert document.sections[1].text == "Custom item text."


def test_bold_item_references_keep_the_next_risk_passage_in_item_1a() -> None:
    html = """
    <h2>Part II. Other Information</h2>
    <h3>Item 1A. Risk Factors</h3>
    <p><span style="font-weight:700">Item 5 of Part II contains additional information.</span></p>
    <p style="font-weight:bold">Item 5. Other Information appears on page 34.</p>
    <p style="font-weight:bold">Item 7 describes additional risks.</p>
    <p>Supply disruptions could increase costs.</p>
    <p style="font-weight:bold">Item 7. Unmapped disclosure</p>
    <p>Additional disclosure.</p>
    <table style="font-weight:bold"><tr><td>Item 6</td><td>Exhibit Index</td></tr></table>
    <p>Exhibit 31.</p>
    """

    document = SecFilingHtmlParser().parse(html, form_type="10-Q")

    assert [(section.path, section.text) for section in document.sections] == [
        (
            "part_ii_item_1a",
            "Item 5 of Part II contains additional information.\n"
            "Item 5. Other Information appears on page 34.\n"
            "Item 7 describes additional risks.\nSupply disruptions could increase costs.",
        ),
        ("part_ii_item_7", "Additional disclosure."),
        ("part_ii_item_6", "Exhibit 31."),
    ]
    assert document.sections[-1].heading == "Item 6 | Exhibit Index"


def test_decimal_disclosures_with_parentheses_or_commas_stay_in_quarterly_item() -> (
    None
):
    html = """
        <h2>Part II</h2><h3>Item 5. Other Information</h3><p>Current disclosures.</p>
        <h3>Item 5.02(b) Departure</h3><p>Director resigned.</p>
        <h3>Item 5.07, Shareholder vote</h3><p>Voting results.</p>
        <h3>Item 6. Exhibits</h3><p>Exhibit index.</p>
    """

    document = SecFilingHtmlParser().parse(html, form_type="10-Q")

    assert [s.path for s in document.sections] == ["part_ii_item_5", "part_ii_item_6"]
    assert document.sections[0].text.splitlines() == [
        "Current disclosures.",
        "Item 5.02(b) Departure",
        "Director resigned.",
        "Item 5.07, Shareholder vote",
        "Voting results.",
    ]
