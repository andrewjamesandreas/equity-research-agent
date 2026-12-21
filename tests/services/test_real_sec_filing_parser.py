"""Replay SEC parser regressions on portable excerpts and available local originals."""

import json
from datetime import date
from hashlib import sha256
from pathlib import Path

import pytest

from app.services.documents.sec_edgar.chunker import (
    ChunkingContext,
    SecDocumentChunker,
)
from app.services.documents.sec_edgar.filing_parsers import (
    SecFilingHtmlParser,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    resolve_chunking_policy,
)


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy


FIXTURE_ROOT = Path(__file__).parents[1] / "fixtures" / "sec_edgar"

LOCAL_ORIGINALS = FIXTURE_ROOT.parents[2] / ".scratch" / "sec-filing-originals"

AMAZON_8K_DIRECTORY = FIXTURE_ROOT / "0001193125-22-289041"
AMAZON_8K_ORIGINAL = (
    AMAZON_8K_DIRECTORY
    / json.loads((AMAZON_8K_DIRECTORY / "manifest.json").read_text())["document_name"]
)


def _sources(portable: str, original: Path) -> list[str]:
    """Collect full-local only when its original exists.

    The suite runner fails on skipped tests, and CI never has the originals.
    """
    return [portable, "full-local"] if original.is_file() else [portable]


def _filing_bytes(accession: str, document_name: str, source: str) -> bytes:
    directory = FIXTURE_ROOT / accession
    manifest = json.loads((directory / "manifest.json").read_text())
    if source == "full-local":
        path = LOCAL_ORIGINALS / accession / document_name
        expected = manifest["raw_sha256"]
    else:
        path = directory / "parser-excerpt.htm"
        expected = manifest["excerpt_sha256"]
    raw = path.read_bytes()
    assert sha256(raw).hexdigest() == expected
    return raw


REAL_FILING_CASES = [
    pytest.param(
        "0001652044-26-000018",
        "goog-20251231.htm",
        {
            "item_1": "Google is not a conventional company.",
            "item_1a": (
                "Our operations and financial results are subject to various risks "
                "and uncertainties"
            ),
            "item_7": (
                "Please read the following discussion and analysis of our financial "
                "condition and results of operations"
            ),
        },
        id="google-2025-10k",
    ),
    pytest.param(
        "0000037996-26-000015",
        "f-20251231.htm",
        {
            "item_1": "Ford Motor Company was incorporated in Delaware in 1919.",
            "item_1a": "We have listed below the material risk factors applicable to us",
            "item_7": (
                "Trade Policy. To the extent governments in various regions implement "
                "or intensify restrictions or barriers to trade"
            ),
        },
        id="ford-2025-10k",
    ),
]


EIGHT_K_FIXTURE = ("0000037996-26-000155", "f-20260728.htm")


def _with_available_sources(cases: list) -> list:
    return [
        pytest.param(source, *case.values, id=f"{source}-{case.id}")
        for case in cases
        for source in _sources(
            "excerpt", LOCAL_ORIGINALS / case.values[0] / case.values[1]
        )
    ]


@pytest.mark.parametrize(
    ("source", "accession_number", "document_name", "section_probes"),
    _with_available_sources(REAL_FILING_CASES),
)
def test_parses_real_10k_items_and_assigns_content_to_the_correct_sections_and_chunks(
    source: str,
    accession_number: str,
    document_name: str,
    section_probes: dict[str, str],
) -> None:
    raw_html = _filing_bytes(accession_number, document_name, source)
    document = SecFilingHtmlParser().parse(raw_html.decode("ascii"), form_type="10-K")
    section_paths = [section.path for section in document.sections]
    sections_by_path = {section.path: section for section in document.sections}

    assert {"item_1", "item_1a", "item_7", "item_8", "item_15"} <= set(section_paths)
    assert len(section_paths) == len(set(section_paths))
    assert all(section.text for section in document.sections)
    assert all(
        "EntityCentralIndexKey" not in section.text for section in document.sections
    )

    for section_path, probe in section_probes.items():
        assert probe in sections_by_path[section_path].text
        assert all(
            probe not in section.text
            for path, section in sections_by_path.items()
            if path != section_path
        )

    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(
            document_id=1,
            document_sha256=sha256(raw_html).hexdigest(),
            filing_report_date=date(2025, 12, 31),
        ),
        policy=CHUNKING_POLICY,
    )
    chunk_text_by_path: dict[str, str] = {}
    for chunk in chunks:
        path = chunk.chunk_metadata.section_path
        chunk_text_by_path[path] = (
            f"{chunk_text_by_path.get(path, '')}\n{chunk.chunk_payload.chunk_content}"
        )

    for section_path, probe in section_probes.items():
        assert probe in chunk_text_by_path[section_path]
        assert all(
            probe not in chunk_text
            for path, chunk_text in chunk_text_by_path.items()
            if path != section_path
        )


def test_parses_compact_10q_extract_with_part_qualified_item_paths() -> None:
    fixture_directory = FIXTURE_ROOT / "0001604028-26-000037"
    raw_html = (fixture_directory / "wms-20260630.htm").read_bytes()
    manifest = json.loads((fixture_directory / "manifest.json").read_text())

    assert manifest["fixture_kind"] == "compact extract"
    assert manifest["original_raw_sha256"] == (
        "a7b69882272a2a9c616c34abf98531206863ff7658a04f3e142acf99f08422c7"
    )

    document = SecFilingHtmlParser().parse(raw_html.decode("utf-8"), form_type="10-Q")
    sections = {section.path: section for section in document.sections}

    assert set(sections) == {
        "part_i_item_1",
        "part_i_item_2",
        "part_ii_item_1",
        "part_ii_item_1a",
        "part_ii_item_6",
    }
    assert sections["part_i_item_1"].filing_section.value == "financial_statements"
    assert sections["part_ii_item_1"].filing_section.value == "legal_proceedings"
    assert [section.source_anchor for section in sections.values()] == [
        "part-i-item-1",
        "part-i-item-2",
        "part-ii-item-1",
        "part-ii-item-1a",
        "part-ii-item-6",
    ]
    assert "Cash and cash equivalents | 154,533" in sections["part_i_item_1"].text
    assert "various legal proceedings" in sections["part_ii_item_1"].text

    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(
            document_id=1,
            document_sha256=sha256(raw_html).hexdigest(),
            filing_report_date=date(2026, 6, 30),
        ),
        policy=CHUNKING_POLICY,
    )
    assert {chunk.chunk_metadata.section_path for chunk in chunks} == set(sections)
    assert {
        (chunk.chunk_metadata.part, chunk.chunk_metadata.item) for chunk in chunks
    } >= {
        ("I", "1"),
        ("II", "1"),
    }


@pytest.mark.parametrize(
    "source", _sources("excerpt", LOCAL_ORIGINALS.joinpath(*EIGHT_K_FIXTURE))
)
def test_parses_raw_8k_decimal_items_and_keeps_chunks_within_each_item(
    source: str,
) -> None:
    accession_number, document_name = EIGHT_K_FIXTURE
    raw_html = _filing_bytes(accession_number, document_name, source)

    document = SecFilingHtmlParser().parse(raw_html.decode("ascii"), form_type="8-K")
    sections = {section.path: section for section in document.sections}

    assert set(sections) == {"item_2.02", "item_9.01"}
    assert [section.item for section in sections.values()] == ["2.02", "9.01"]
    assert [section.filing_section.value for section in sections.values()] == [
        "results_of_operations",
        "financial_statements_and_exhibits",
    ]
    assert "Ford Motor Company" in sections["item_2.02"].text
    assert "Exhibit 99 | News release dated July 28, 2026" in sections["item_9.01"].text

    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(
            document_id=1,
            document_sha256=sha256(raw_html).hexdigest(),
            filing_report_date=date(2026, 7, 28),
        ),
        policy=CHUNKING_POLICY,
    )

    assert {chunk.chunk_metadata.section_path for chunk in chunks} == set(sections)
    assert all(
        sections[chunk.chunk_metadata.section_path].text[
            chunk.chunk_metadata.start_offset : chunk.chunk_metadata.end_offset
        ]
        == chunk.chunk_payload.chunk_content
        for chunk in chunks
    )


@pytest.mark.parametrize("source", _sources("minimal", AMAZON_8K_ORIGINAL))
def test_amazon_8k_contents_table_yields_unique_chunks_from_body_items(
    source: str,
) -> None:
    if source == "full-local":
        manifest = json.loads((AMAZON_8K_DIRECTORY / "manifest.json").read_text())
        raw_html = AMAZON_8K_ORIGINAL.read_bytes()
        assert sha256(raw_html).hexdigest() == manifest["raw_sha256"]
    else:
        # Preserve the contents rows, intervening page number and table-based body heading.
        raw_html = b"""
            <p>TABLE OF CONTENTS</p>
            <table>
              <tr><td><p style="font-weight:bold">ITEM 1.01. ENTRY INTO A MATERIAL DEFINITIVE AGREEMENT.</p></td><td>3</td></tr>
              <tr><td><span style="font-weight:bold">ITEM 2.03. CREATION OF A DIRECT FINANCIAL OBLIGATION.</span></td><td>3</td></tr>
            </table>
            <p>2</p>
            <table><tr><td><span style="font-weight:bold">ITEM 1.01.</span></td>
              <td>ENTRY INTO A MATERIAL DEFINITIVE AGREEMENT.</td></tr></table>
            <p>On November 18, 2022, Amazon.com, Inc. entered into an agreement.</p>
            <h2>ITEM 2.03. CREATION OF A DIRECT FINANCIAL OBLIGATION.</h2>
            <p>The information in Item 1.01 is incorporated by reference.</p>
            <h2>ITEM 9.01. FINANCIAL STATEMENTS AND EXHIBITS.</h2>
            <p>Exhibit 10.1</p>
        """
    digest = sha256(raw_html).hexdigest()
    context = ChunkingContext(
        document_id=370, document_sha256=digest, filing_report_date=date(2022, 11, 18)
    )
    policy = resolve_chunking_policy(policy_id="sec_document", version="v27")

    document = SecFilingHtmlParser().parse(raw_html.decode(), form_type="8-K")
    chunks = SecDocumentChunker().chunk(document, context=context, policy=policy)

    keys = [
        (c.chunk_metadata.section_path, c.chunk_payload.chunk_index) for c in chunks
    ]
    assert keys.count(("item_1.01", 0)) == 1
    assert len(keys) == len(set(keys))
    assert [s.path for s in document.sections] == [
        "item_1.01",
        "item_2.03",
        "item_9.01",
    ]
    assert chunks[0].chunk_payload.chunk_content.startswith(
        "On November 18, 2022, Amazon.com, Inc."
    )
    sections = {section.path: section.text for section in document.sections}
    for chunk in chunks:
        metadata = chunk.chunk_metadata
        text = sections[metadata.section_path]
        assert 0 <= metadata.start_offset < metadata.end_offset <= len(text)
        assert (
            text[metadata.start_offset : metadata.end_offset]
            == chunk.chunk_payload.chunk_content
        )

    replay = SecFilingHtmlParser().parse(raw_html.decode(), form_type="8-K")
    assert SecDocumentChunker().chunk(replay, context=context, policy=policy) == chunks


@pytest.mark.parametrize(
    ("accession", "financial_probe", "other_probe"),
    [
        ("0001628280-17-004790", "STATEMENTS OF OPERATIONS (Unaudited)", "None."),
        (
            "0001664703-19-000014",
            "Condensed Consolidated Balance Sheets",
            "in lieu of a Current Report on Form 8-K",
        ),
    ],
)
def test_quarterly_body_headings_recover_financial_and_other_information_passages(
    accession: str, financial_probe: str, other_probe: str
) -> None:
    fixture = FIXTURE_ROOT / accession
    manifest = json.loads((fixture / "manifest.json").read_text())
    raw = (fixture / manifest["document_name"]).read_bytes()

    document = SecFilingHtmlParser().parse(raw.decode(), form_type="10-Q")
    chunks = SecDocumentChunker().chunk(
        document,
        context=ChunkingContext(1, sha256(raw).hexdigest(), None),
        policy=CHUNKING_POLICY,
    )

    assert [section.path for section in document.sections] == [
        "part_i_item_1",
        "part_ii_item_5",
    ]
    for section, chunk, probe in zip(
        document.sections, chunks, (financial_probe, other_probe), strict=True
    ):
        metadata = chunk.chunk_metadata
        assert metadata.section_path == section.path
        assert metadata.source_anchor == section.source_anchor
        assert metadata.source_anchor
        assert probe in chunk.chunk_payload.chunk_content
        assert section.text[metadata.start_offset : metadata.end_offset] == (
            chunk.chunk_payload.chunk_content
        )
