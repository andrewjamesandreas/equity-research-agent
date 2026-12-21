"""Span acquisition and frozen span preparation over selected SEC evidence."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from app.services.documents.sec_edgar import chunk_citation_spans
from app.services.documents.sec_edgar.chunk_citation_spans import (
    VERSION as STRUCTURAL_VERSION,
    ChunkCitationSpans,
    StructuralSpan,
    StructuralTableRange,
    parse_verified_filing,
    project_verified_chunk,
    saved_citation_spans,
    with_citation_spans,
)
from app.services.documents.sec_edgar.chunker import (
    ChunkingContext,
    SecDocumentChunker,
)
from app.services.documents.sec_edgar.filing_parsers import (
    SecFilingHtmlParser,
    filing_parser_for_policy,
)
from app.services.research_jobs.question_assessment import span_preparation
from app.services.research_jobs.question_assessment.citations import (
    CitationValidationError,
    local_passage_mapping,
    resolve_question_assessment,
    resolve_span_citations,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    FrozenSpanManifest,
    SpanManifestPreparationError,
    prepare_span_input,
    recover_span_input,
    saved_span_input,
    verify_span_manifest,
)
from app.services.documents.regulatory_filings.policies import (
    SEC_PARSER_RELEASES,
)


SEC_FIXTURES = Path(__file__).parents[1] / "fixtures/sec_edgar"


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


@pytest.fixture(scope="module")
def make_input():
    fixture = Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    case = load_reviewed_fixtures(fixture).cases[0]

    def build(
        text: str, *, chunk_start: int = 0, document_sha256: str | None = None
    ) -> QuestionAssessmentInput:
        selected = case.model_copy(update={"evidence": (text,)}).question_input()
        if not chunk_start and document_sha256 is None:
            return selected
        changes = {"start_offset": chunk_start, "end_offset": chunk_start + len(text)}
        if document_sha256 is not None:
            changes["document_sha256"] = document_sha256
        source = selected.evidence[0].source.model_copy(update=changes)
        evidence = selected.evidence[0].model_copy(update={"source": source})
        return QuestionAssessmentInput.model_validate(
            {
                **selected.model_dump(mode="python"),
                "evidence": (evidence,),
                "content_digest": "",
            }
        )

    return build


def citation_spans_for(source, spans=(), table_ranges=()):
    return ChunkCitationSpans(
        version=STRUCTURAL_VERSION,
        document_sha256=source.document_sha256,
        chunk_sha256=source.chunk_content_sha256,
        section_path=source.section_path,
        spans=spans,
        table_ranges=table_ranges,
    )


@pytest.mark.parametrize(
    ("chunk_start_text", "expected_units"),
    [
        ("results", ["dollars in millions"]),
        ("millions", []),
    ],
)
def test_bold_table_rows_and_complete_clipped_units_remain_citable(
    make_input, chunk_start_text, expected_units
):
    html = b"""<h1>Item 8. Financial Statements</h1>
<p>Annual results were as follows (dollars in millions):</p>
<table><tr><th>2025</th></tr>
<tr><td><span style="font-weight:700">Research and<br>development</span></td><td>$34,550</td></tr></table>"""
    section = SecFilingHtmlParser().parse(html.decode(), form_type="10-K").sections[0]
    start = section.text.index(chunk_start_text)
    selected = make_input(
        section.text[start:],
        chunk_start=start,
        document_sha256=sha256(html).hexdigest(),
    )
    source = selected.evidence[0].source
    citation_spans = _project_chunk(
        saved_html=html,
        chunking_policy=source.chunking_policy,
        document_sha256=source.document_sha256,
        form_type="10-K",
        section_path=source.section_path,
        chunk_start=start,
        chunk_content=source.content,
        chunk_sha256=source.chunk_content_sha256,
    )

    prepared = prepare_span_input(selected, {"E1": citation_spans})

    selectable = [span for span in prepared.manifest.spans if span.selectable]
    assert [span.text for span in selectable if span.kind == "unit"] == expected_units
    assert [
        (span.kind, span.text) for span in selectable if span.kind.startswith("table_")
    ] == [("table_header", "2025"), ("table_row", "Research and development | $34,550")]
    assert all(
        source.content[span.start_offset : span.end_offset] == span.text
        for span in selectable
    )
    assert any(not span.selectable for span in prepared.manifest.spans)


def test_two_selected_passages_share_one_parse_and_keep_their_spans(make_input):
    html = b"<h1>Item 8. Financial Statements</h1><p>Revenue grew.</p><p>Operating expenses fell during the quarter.</p>"
    checksum = sha256(html).hexdigest()
    section = SecFilingHtmlParser().parse(html.decode(), form_type="10-K").sections[0]
    selected = make_input(
        "Revenue grew.",
        chunk_start=section.text.index("Revenue grew."),
        document_sha256=checksum,
    )
    first = selected.evidence[0]
    second = make_input(
        "Operating expenses fell during the quarter.",
        chunk_start=section.text.index("Operating expenses fell during the quarter."),
        document_sha256=checksum,
    ).evidence[0]
    second = second.model_copy(
        update={
            "evidence_ref": "E2",
            "source": second.source.model_copy(
                update={
                    "chunk_id": first.source.chunk_id + "-second",
                    "chunk_index": first.source.chunk_index + 1,
                }
            ),
        }
    )
    question = QuestionAssessmentInput.model_validate(
        {
            **selected.model_dump(),
            "evidence": (first, second),
            "selection_k": 2,
            "content_digest": "",
        }
    )
    doc_id = first.source.document_id
    with patch.object(
        chunk_citation_spans,
        "parse_verified_filing",
        wraps=chunk_citation_spans.parse_verified_filing,
    ) as parse:
        prepared = span_preparation.project_question_input(
            question, {doc_id: html}, {doc_id: ("key", checksum, "10-K")}
        )

    assert parse.call_count == 1
    assert [(span.evidence_ref, span.text) for span in prepared.manifest.spans] == [
        ("E1", first.source.content),
        ("E2", second.source.content),
    ]


@pytest.mark.parametrize(
    ("form_type", "html"),
    [
        pytest.param(
            "10-K",
            b"""<h1>Item 7. Management's Discussion</h1><p>Values in millions.</p>
<table><tr><th>Year</th><th>Revenue</th></tr><tr><td>2025</td><td>12.3</td></tr>
<tr><td>2024</td><td>10.1</td></tr></table><p>(a) Unaudited.</p>
<p>Amounts exclude affiliates.</p>""",
            id="10-K",
        ),
        pytest.param(
            "10-Q",
            (SEC_FIXTURES / "0001604028-26-000037/wms-20260630.htm").read_bytes(),
            id="10-Q",
        ),
        pytest.param(
            "8-K",
            (SEC_FIXTURES / "0000037996-26-000155/parser-excerpt.htm").read_bytes(),
            id="8-K",
        ),
    ],
)
def test_chunk_time_citation_spans_match_reparse_and_freeze_identical_manifests(
    make_input, form_type, html
):
    # Arrange
    policy = SEC_PARSER_RELEASES[-1].policy
    checksum = sha256(html).hexdigest()
    document = filing_parser_for_policy(policy.policy_id, policy.version).parse(
        html.decode(), form_type=form_type
    )
    template = make_input("Placeholder.")
    document_id = template.evidence[0].source.document_id
    chunks = with_citation_spans(
        document,
        document_sha256=checksum,
        chunks=SecDocumentChunker().chunk(
            document,
            context=ChunkingContext(document_id, checksum, None),
            policy=policy,
        ),
    )
    evidence = tuple(
        template.evidence[0].model_copy(
            update={
                "evidence_ref": f"E{index}",
                "source": template.evidence[0].source.model_copy(
                    update={
                        "chunk_id": chunk.chunk_payload.chunk_id,
                        "content": chunk.chunk_payload.chunk_content,
                        "chunk_content_sha256": chunk.chunk_metadata.chunk_content_sha256,
                        "document_sha256": checksum,
                        "form_type": form_type,
                        "section_path": chunk.chunk_metadata.section_path,
                        "start_offset": chunk.chunk_metadata.start_offset,
                        "end_offset": chunk.chunk_metadata.end_offset,
                        "chunk_index": chunk.chunk_payload.chunk_index,
                        "chunking_policy": policy,
                    }
                ),
            }
        )
        for index, chunk in enumerate(chunks, start=1)
    )
    question = QuestionAssessmentInput.model_validate(
        {
            **template.model_dump(mode="python"),
            "chunking_policy": policy,
            "selection_k": len(evidence),
            "evidence": evidence,
            "content_digest": "",
        }
    )

    # Act
    saved = span_preparation.prepare_saved_question_input(
        question,
        {chunk.chunk_payload.chunk_id: chunk.citation_spans for chunk in chunks},
    )
    reparsed = span_preparation.project_question_input(
        question, {document_id: html}, {document_id: ("key", checksum, form_type)}
    )

    # Assert
    saved_spans = [saved_citation_spans(c.citation_spans) for c in chunks]
    assert any(item.table_ranges for item in saved_spans)
    assert saved_spans == [
        _project_chunk(
            saved_html=html,
            chunking_policy=policy,
            document_sha256=checksum,
            form_type=form_type,
            section_path=item.source.section_path,
            chunk_start=item.source.start_offset,
            chunk_content=item.source.content,
            chunk_sha256=item.source.chunk_content_sha256,
        )
        for item in evidence
    ]
    assert saved == reparsed


def test_saved_v2_manifest_recovers_without_changing_its_ids_or_rendered_input():
    path = (
        Path(__file__).parents[1]
        / "fixtures/sec_extraction/span-input-filing-structure-v2.json"
    )
    snapshot = json.loads(path.read_text())
    selected = QuestionAssessmentInput.model_validate(snapshot["input"])

    recovered = recover_span_input(snapshot["prepared"], selected)

    assert saved_span_input(recovered) == snapshot["prepared"]


@pytest.mark.parametrize(
    ("text", "chunk_start", "expected"),
    [
        (
            "Dr. Lee reported 12.3 million. Café rose.",
            0,
            [
                ("sentence", "Dr. Lee reported 12.3 million."),
                ("sentence", "Café rose."),
            ],
        ),
        (
            "Café rose. Café rose.",
            0,
            [("sentence", "Café rose."), ("sentence", "Café rose.")],
        ),
        (
            "middle fragment. Complete sentence. tail",
            12,
            [
                ("prose_fragment", "middle fragment."),
                ("sentence", "Complete sentence."),
                ("prose_fragment", "tail"),
            ],
        ),
    ],
)
def test_prose_manifest_keeps_exact_distinct_ranges_and_edge_fragments(
    make_input, text, chunk_start, expected
):
    # Arrange
    selected = make_input(text, chunk_start=chunk_start)
    source = selected.evidence[0].source
    citation_spans = {"E1": citation_spans_for(source)}

    # Act
    prepared = prepare_span_input(selected, citation_spans)
    again = prepare_span_input(selected, citation_spans)

    # Assert
    manifest = prepared.manifest
    assert isinstance(manifest, FrozenSpanManifest)
    assert prepared == again
    assert [(span.kind, span.text) for span in manifest.spans] == expected
    assert [span.span_id for span in manifest.spans] == [
        f"E1-S{index}" for index in range(1, len(expected) + 1)
    ]
    assert all(
        source.content[span.start_offset : span.end_offset] == span.text
        for span in manifest.spans
    )
    assert [span.selectable for span in manifest.spans] == [
        kind == "sentence" for kind, _ in expected
    ]
    rendered = json.loads(prepared.model_visible_input)
    segments = rendered["evidence"][0]["segments"]
    assert "content" not in rendered["evidence"][0]["source"]
    assert "".join(segment["text"] for segment in segments) == text
    verify_span_manifest(manifest, selected)


def test_table_manifest_links_selectable_context_without_invented_rows(make_input):
    # Arrange
    text = "Values in millions.\nCaption. Year | Value | 2025 | 12.3\n(a) Unaudited."
    selected = make_input(text)
    source = selected.evidence[0].source
    parts = [
        ("unit", "Values in millions.", None),
        ("table_header", "Year | Value", 0),
        ("table_row", "2025 | 12.3", 1),
        ("footnote", "(a) Unaudited.", None),
    ]
    structure = tuple(
        StructuralSpan(
            kind=kind,
            start=text.index(value),
            end=text.index(value) + len(value),
            text=value,
            table_index=0,
            row_index=row_index,
        )
        for kind, value, row_index in parts
    )

    # Act
    table_range = StructuralTableRange(
        start=text.index("Caption."),
        end=text.index("2025 | 12.3") + len("2025 | 12.3"),
        table_index=0,
    )
    prepared = prepare_span_input(
        selected, {"E1": citation_spans_for(source, structure, (table_range,))}
    )

    # Assert
    manifest = prepared.manifest
    assert isinstance(manifest, FrozenSpanManifest)
    assert [(span.kind, span.text) for span in manifest.spans] == [
        (kind, value) for kind, value, _ in parts
    ]
    assert manifest.spans[2].context_span_ids == ("E1-S1", "E1-S2", "E1-S4")
    assert all("Caption." not in span.text for span in manifest.spans)
    assert all(
        source.content[span.start_offset : span.end_offset] == span.text
        for span in manifest.spans
    )
    rendered = json.loads(prepared.model_visible_input)
    assert any(
        segment["kind"] == "non_selectable_structure" and "Caption." in segment["text"]
        for segment in rendered["evidence"][0]["segments"]
    )
    assert (
        "".join(segment["text"] for segment in rendered["evidence"][0]["segments"])
        == text
    )


@pytest.mark.parametrize("change", ["missing", "wrong_hash"])
def test_missing_or_invalid_structure_fails_before_a_candidate_call(make_input, change):
    # Arrange
    selected = make_input("2025 | 12.3")
    source = selected.evidence[0].source
    citation_spans = citation_spans_for(source)
    if change == "wrong_hash":
        citation_spans = ChunkCitationSpans(
            version=citation_spans.version,
            document_sha256=citation_spans.document_sha256,
            chunk_sha256="0" * 64,
            section_path=citation_spans.section_path,
            spans=(),
        )
    # Act and assert
    with pytest.raises(SpanManifestPreparationError) as error:
        prepare_span_input(
            selected, {} if change == "missing" else {"E1": citation_spans}
        )
    assert error.value.code == "span_preparation_failed"


def test_table_fragment_is_not_selectable(make_input):
    # Arrange
    selected = make_input("2025 | 12.3")
    source = selected.evidence[0].source
    citation_spans = citation_spans_for(
        source,
        (StructuralSpan("table_fragment", 0, len(source.content), source.content, 0),),
        (StructuralTableRange(0, len(source.content), 0),),
    )

    # Act
    prepared = prepare_span_input(selected, {"E1": citation_spans})

    # Assert
    assert isinstance(prepared.manifest, FrozenSpanManifest)
    assert [(span.kind, span.selectable) for span in prepared.manifest.spans] == [
        ("table_fragment", False)
    ]


def test_multiple_span_ids_become_distinct_exact_passages_with_shared_links(make_input):
    selected = make_input("First rose. Second fell.")
    source = selected.evidence[0].source
    prepared = prepare_span_input(selected, {"E1": citation_spans_for(source)})
    proposal = ProposedSpanQuestionAssessment.model_validate(
        {
            "status": "conflicting_evidence",
            "answer": None,
            "assessment_rationale": "The selected claims differ.",
            "missing_information": [],
            "limitations": [],
            "findings": [
                {
                    "finding_ref": "F1",
                    "statement": "Both claims were reported.",
                    "passage_refs": ["P1", "P2"],
                }
            ],
            "passages": [
                {
                    "passage_ref": "P1",
                    "evidence_ref": "E1",
                    "span_ids": ["E1-S1", "E1-S2"],
                },
                {"passage_ref": "P2", "evidence_ref": "E1", "span_ids": ["E1-S2"]},
            ],
            "conflicts": [
                {
                    "description": "The claims differ.",
                    "passage_refs": ["P1", "P2"],
                    "resolved": False,
                    "explanation": "Both are selected.",
                }
            ],
        }
    )

    assessment = resolve_question_assessment(
        question_input=selected,
        proposal=proposal,
        prepared=prepared,
    )
    mapping = local_passage_mapping(
        question_input=selected,
        proposal=proposal,
        assessment=assessment,
        prepared=prepared,
    )

    assert [
        (item.exact_excerpt, item.start_offset, item.end_offset)
        for item in assessment.passages
    ] == [("First rose.", 0, 11), ("Second fell.", 12, 24)]
    assert assessment.findings[0].passage_ids == tuple(
        item.passage_id for item in assessment.passages
    )
    assert assessment.conflicts[0].passage_ids == tuple(
        item.passage_id for item in assessment.passages
    )
    assert mapping == {
        "P1": tuple(str(item.passage_id) for item in assessment.passages),
        "P2": (str(assessment.passages[1].passage_id),),
    }


@pytest.mark.parametrize(
    ("evidence_ref", "span_id", "code", "message"),
    [
        ("E1", "E9-S1", "unknown_span", "Passage P1 selects unknown span E9-S1"),
        (
            "E1",
            "E2-S1",
            "foreign_span",
            "Span E2-S1 belongs to another evidence reference",
        ),
        (
            "E9",
            "E1-S1",
            "unknown_evidence",
            "Passage P1 must reference supplied evidence",
        ),
        ("E2", "E2-S1", "non_selectable_span", "Span E2-S1 is not selectable"),
    ],
)
def test_bad_span_selection_after_a_resolved_passage_raises_its_correction_issue(
    make_input, evidence_ref, span_id, code, message
):
    selected = make_input("First rose. Second fell.")
    source = selected.evidence[0].source
    second = make_input("Third rose").evidence[0]
    second_source = second.source.model_copy(
        update={"chunk_id": "second", "chunk_index": 1}
    )
    selected = selected.model_copy(
        update={
            "evidence": (
                selected.evidence[0],
                second.model_copy(
                    update={"evidence_ref": "E2", "source": second_source}
                ),
            ),
            "content_digest": "",
        }
    )
    selected = type(selected).model_validate(selected.model_dump())
    prepared = prepare_span_input(
        selected,
        {"E1": citation_spans_for(source), "E2": citation_spans_for(second_source)},
    )
    proposal = ProposedSpanQuestionAssessment.model_validate(
        {
            "status": "answered",
            "answer": "First rose.",
            "assessment_rationale": "The evidence reports this.",
            "missing_information": [],
            "limitations": [],
            "conflicts": [],
            "findings": [
                {
                    "finding_ref": "F1",
                    "statement": "First rose.",
                    "passage_refs": ["P0", "P1"],
                }
            ],
            "passages": [
                {"passage_ref": "P0", "evidence_ref": "E1", "span_ids": ["E1-S1"]},
                {
                    "passage_ref": "P1",
                    "evidence_ref": evidence_ref,
                    "span_ids": [span_id],
                },
            ],
        }
    )

    with pytest.raises(CitationValidationError, match=message) as raised:
        resolve_span_citations(prepared, selected, proposal)

    assert raised.value.code == code


@pytest.mark.parametrize("change", ["source", "version"])
def test_saved_manifest_replay_rejects_changed_input_or_segmentation(
    make_input, change
):
    # Arrange
    selected = make_input("Café rose.")
    manifest = prepare_span_input(
        selected, {"E1": citation_spans_for(selected.evidence[0].source)}
    ).manifest
    assert isinstance(manifest, FrozenSpanManifest)

    # Act and assert
    with pytest.raises(SpanManifestPreparationError) as error:
        verify_span_manifest(
            manifest,
            make_input("Café fell.") if change == "source" else selected,
            segmentation_version="span-segmentation/v2"
            if change == "version"
            else manifest.segmentation_version,
        )
    assert error.value.code == "span_preparation_failed"


class _UnsavedFilingSource:
    """Has no saved citation spans, so every question reparses filing 1."""

    async def load_saved_citation_spans(self, chunk_ids):
        return dict.fromkeys(chunk_ids)

    async def load_filing_identities(self, document_ids):
        return {1: span_preparation.FilingIdentity("filing.htm", "hash", "10-Q")}


async def test_cancelled_caller_keeps_projection_slot_until_thread_finishes(
    monkeypatch,
):
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    projecting = asyncio.Event()
    release = Event()
    reads = []
    first = SimpleNamespace(
        evidence=[SimpleNamespace(source=SimpleNamespace(document_id=1, chunk_id="c1"))]
    )
    second = SimpleNamespace(evidence=first.evidence)
    store = _UnsavedFilingSource()

    async def read(key):
        assert get_ident() == loop_thread
        reads.append(key)
        return b"html"

    def project(question, html, identities):
        assert get_ident() != loop_thread
        if question is first:
            loop.call_soon_threadsafe(projecting.set)
            assert release.wait(5), "event loop could not run while projecting"
        raise SpanManifestPreparationError("invalid saved filing")

    monkeypatch.setattr(span_preparation, "project_question_input", project)
    storage = SimpleNamespace(read=read)
    active = asyncio.create_task(
        span_preparation.prepare_question_span_input(first, store, storage)
    )

    try:
        await asyncio.wait_for(projecting.wait(), 2)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        queued = asyncio.create_task(
            span_preparation.prepare_question_span_input(second, store, storage)
        )
        await asyncio.sleep(0)
        assert reads == ["filing.htm"]
        assert not queued.done()
    finally:
        release.set()

    with pytest.raises(SpanManifestPreparationError, match="invalid saved filing"):
        await asyncio.wait_for(queued, 2)
    assert reads == ["filing.htm", "filing.htm"]
