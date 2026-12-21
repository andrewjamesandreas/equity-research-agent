"""Assessment inputs retain only selected, verified packet evidence."""

from datetime import date
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

import pytest

from app.services.research_jobs.question_assessment.inputs import (
    ResearchJobContext,
    SelectedEvidenceSource,
    QuestionAssessmentInput,
    assemble_question_input,
)
from app.services.documents.regulatory_filings.policies import RetrievedChunk
from app.services.research_jobs.sec_evidence.retrieval_configuration import SearchMethod
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    EvidenceSelection,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    PublishedEvidencePacket,
)


def fixture_inputs(configuration):
    question = configuration.execution_settings.question_set.questions[0]
    policy = configuration.execution_settings.chunking_policy
    context = ResearchJobContext(
        research_job_id=UUID(int=1),
        owner_user_id=UUID(int=2),
        ticker="AAPL",
        packet_id=UUID(int=3),
    )
    sources = tuple(
        SelectedEvidenceSource(
            chunk_id=chunk_id,
            operation_id=UUID(int=4),
            document_id=1,
            content=content,
            chunk_content_sha256=sha256(content.encode()).hexdigest(),
            document_sha256="a" * 64,
            source_url="https://www.sec.gov/source.htm",
            cik="0000320193",
            accession_number="0000320193-25-000001",
            document_name="source.htm",
            form_type="10-K",
            filing_date=date(2025, 2, 1),
            reporting_period=date(2024, 12, 31),
            filing_section="business",
            section_path="item_1",
            section_heading="Business",
            source_anchor="item-1",
            part=None,
            item="1",
            document_pages=(),
            start_offset=0,
            end_offset=len(content),
            chunk_index=index,
            chunking_policy=policy,
        )
        for index, (chunk_id, content) in enumerate(
            [
                ("z-first", "Revenue grew 20%"),
                ("a-second", "Margin grew 5%"),
                ("unselected", "Do not use this evidence"),
            ]
        )
    )
    embedding = configuration.execution_settings.embedding_policy
    chunks = tuple(
        RetrievedChunk(
            **source.model_dump(
                exclude={
                    "chunk_content_sha256",
                    "reporting_period",
                    "part",
                    "item",
                    "document_pages",
                    "chunking_policy",
                }
            ),
            score=0.9,
            chunking_policy_id=policy.policy_id,
            chunking_policy_version=policy.version,
            embedding_policy_id=embedding.policy_id,
            embedding_policy_version=embedding.version,
            embedding_model=embedding.model,
            embedding_model_revision=embedding.model_revision,
        )
        for source in sources
    )
    packet = PublishedEvidencePacket(
        id=context.packet_id,
        research_job_id=context.research_job_id,
        processing_job_id=UUID(int=5),
        question_set=configuration.execution_settings.question_set,
        query_outcomes=tuple(
            EvidenceQueryOutcome(query.query_id, chunks)
            for item in configuration.execution_settings.question_set.questions
            for query in item.queries
        ),
        evidence_selection=EvidenceSelection(k=2),
        configuration_record_id=UUID(int=6),
        configuration_execution_digest=configuration.execution_digest,
    )
    return context, packet, question, sources


def test_reconstruction_preserves_selected_order_and_pinned_question(
    sec_retrieval_configuration,
):
    context, packet, question, sources = fixture_inputs(sec_retrieval_configuration)
    result = assemble_question_input(
        context=context,
        packet=packet,
        question_id=question.question_id,
        sources=sources[:2][::-1],
        permitted_document_ids=(1,),
        chunking_policy=sec_retrieval_configuration.execution_settings.chunking_policy,
    )
    assert result.question == question
    assert [(item.evidence_ref, item.source.chunk_id) for item in result.evidence] == [
        ("E1", "z-first"),
        ("E2", "a-second"),
    ]
    assert result.evidence[0].source.reporting_period == date(2024, 12, 31)
    assert "Do not use this evidence" not in result.model_dump_json()
    assert result.context == context


def reconstruct(
    configuration, *, context=None, packet=None, sources=None, permitted_ids=(1,)
):
    saved_context, saved_packet, question, saved_sources = fixture_inputs(configuration)
    return assemble_question_input(
        context=context or saved_context,
        packet=packet or saved_packet,
        question_id=question.question_id,
        sources=sources if sources is not None else saved_sources[:2],
        permitted_document_ids=permitted_ids,
        chunking_policy=configuration.execution_settings.chunking_policy,
    )


def test_queries_repeating_chunks_do_not_repeat_evidence(sec_retrieval_configuration):
    _, packet, _, _ = fixture_inputs(sec_retrieval_configuration)
    packet = replace(
        packet,
        retrieval_policy_id="rrf_hybrid",
        query_outcomes=tuple(
            replace(outcome, search_method=method)
            for outcome in packet.query_outcomes
            for method in (SearchMethod.SEMANTIC, SearchMethod.KEYWORD)
        ),
    )
    result = reconstruct(sec_retrieval_configuration, packet=packet)
    assert [item.source.chunk_id for item in result.evidence] == ["z-first", "a-second"]


def test_empty_selection_retains_question_and_scope(sec_retrieval_configuration):
    context, packet, question, _ = fixture_inputs(sec_retrieval_configuration)
    empty = replace(
        packet,
        query_outcomes=tuple(
            replace(outcome, results=()) for outcome in packet.query_outcomes
        ),
    )
    result = reconstruct(sec_retrieval_configuration, packet=empty, sources=())
    assert result.evidence == ()
    assert result.question == question
    assert result.selection_k == 2
    assert result.permitted_document_ids == (1,)


@pytest.mark.parametrize(
    "change,message",
    [
        ("job", "Packet differs from ResearchJob context"),
        ("packet", "Packet differs from ResearchJob context"),
        ("unconfigured", "Assessment requires a configured published packet"),
        ("scope", "Selected chunk is outside the permitted retrieval scope"),
        ("policy", "Selected chunk policy differs from the pinned policy"),
        ("operation", "Selected chunk has no authoritative source"),
        ("citation", "Selected citation differs from authoritative stored evidence"),
        ("missing", "Selected chunk has no authoritative source"),
        ("duplicate", "Duplicate authoritative source identities"),
    ],
)
def test_reconstruction_rejects_mismatched_inputs(
    sec_retrieval_configuration, change, message
):
    context, packet, _, sources = fixture_inputs(sec_retrieval_configuration)
    permitted_ids = (1,)
    if change in {"job", "packet"}:
        field = "research_job_id" if change == "job" else "packet_id"
        context = context.model_copy(update={field: UUID(int=99)})
    elif change == "unconfigured":
        packet = replace(packet, configuration_record_id=None)
    elif change == "policy":
        other_policy = sources[0].chunking_policy.model_copy(
            update={"version": "other"}
        )
        sources = (
            sources[0].model_copy(update={"chunking_policy": other_policy}),
            sources[1],
        )
    elif change == "scope":
        permitted_ids = (99,)
    elif change == "operation":
        sources = (
            sources[0].model_copy(update={"operation_id": UUID(int=99)}),
            sources[1],
        )
    elif change == "citation":
        sources = (
            sources[0].model_copy(
                update={"source_url": "https://www.sec.gov/other.htm"}
            ),
            sources[1],
        )
    elif change == "missing":
        sources = sources[1:2]
    else:
        sources = (*sources[:2], sources[0])
    with pytest.raises(ValueError, match=message):
        reconstruct(
            sec_retrieval_configuration,
            context=context,
            packet=packet,
            sources=sources,
            permitted_ids=permitted_ids,
        )


def test_digest_is_reproducible_and_covers_context_and_provenance(
    sec_retrieval_configuration,
):
    context, _, _, sources = fixture_inputs(sec_retrieval_configuration)
    first = reconstruct(sec_retrieval_configuration)
    assert first == reconstruct(
        sec_retrieval_configuration, sources=sources[:2][::-1], permitted_ids=(1, 1)
    )
    assert QuestionAssessmentInput.model_validate_json(first.model_dump_json()) == first
    for changed in (
        reconstruct(
            sec_retrieval_configuration,
            context=context.model_copy(update={"ticker": "MSFT"}),
        ),
        reconstruct(
            sec_retrieval_configuration,
            sources=(
                sources[0].model_copy(update={"reporting_period": None}),
                sources[1],
            ),
        ),
    ):
        assert changed.content_digest != first.content_digest
    altered = first.model_dump(mode="json")
    altered["question"]["answer_guidance"] = "Different instructions"
    with pytest.raises(ValueError, match="digest"):
        QuestionAssessmentInput.model_validate(altered)
