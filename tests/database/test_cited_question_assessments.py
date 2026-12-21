"""Cited question publication and recovery through the owned repository seam."""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.citations import (
    SUPPORTED_ASSESSMENT_VERSIONS,
    local_passage_mapping,
    resolve_question_assessment,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.documents.sec_edgar.chunk_citation_spans import (
    VERSION as STRUCTURAL_VERSION,
    ChunkCitationSpans,
    StructuralSpan,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    prepare_span_input,
    saved_span_input,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.crud.documents.sec_filing_documents import SecFilingDocumentRepository
from assessment_publication_fixtures import SUPPORTED_VERSIONS, cited_result
from claim_helpers import completion_token
from sec_extraction_test_fixtures import saved_v1_configuration
from database.research_jobs.models import ResearchJob
from database.documents.models import (
    Document,
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunks,
    SecEvidencePacket,
    SecEvidencePacketCitation,
    SecEvidencePacketQuery,
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
)
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionCitedPassage,
    QuestionEvidenceFinding,
    QuestionExecution,
    QuestionFindingPassage,
)


@pytest.fixture
def proposal():
    return {
        "status": "partial",
        "answer": "Revenue grew 20%; the reporting period is unspecified.",
        "assessment_rationale": "Growth is disclosed but its reporting period is missing.",
        "missing_information": ["Reporting period"],
        "limitations": ["Selected evidence only"],
        "conflicts": [],
        "findings": [
            {
                "finding_ref": "growth",
                "statement": "Revenue grew 20%.",
                "passage_refs": ["metric", "value"],
            }
        ],
        "passages": [
            {
                "passage_ref": "metric",
                "evidence_ref": "E1",
                "exact_excerpt": "Revenue",
            },
            {"passage_ref": "value", "evidence_ref": "E1", "exact_excerpt": "20%"},
        ],
    }


@pytest.fixture
async def cited_completion(
    published_input, assessment_repository, assessment_configuration, proposal
):
    inputs, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    question_input = await inputs.get_for_research_job(job.id, job.user_id, "revenue")
    started = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)
    assessment, audit = cited_result(
        question_input,
        proposal,
        batch.configuration_digest,
        model_messages=(
            {"kind": "response", "content": "deterministic test proposal"},
        ),
        provider_latency_ms=12.5,
        started_at=started,
        completed_at=started + timedelta(seconds=1),
    )
    return job, batch, question_input, assessment, audit


async def test_multi_passage_assessment_and_successful_audit_are_recovered_exactly(
    cited_completion, assessment_repository
):
    job, batch, question_input, assessment, audit = cited_completion
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    recovered = await assessment_repository.get_assessment(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert recovered == completed
    assert all(
        passage.source.content[passage.start_offset : passage.end_offset]
        == passage.exact_excerpt
        for passage in recovered.result.passages
    )
    assert completed.id == assessment.assessment_id
    assert completed.result.status == "partial"
    assert completed.result.findings == assessment.findings
    assert completed.result.passages == assessment.passages
    assert [p.exact_excerpt for p in completed.result.passages] == ["Revenue", "20%"]
    assert [(p.start_offset, p.end_offset) for p in completed.result.passages] == [
        (0, 7),
        (13, 16),
    ]
    assert completed.execution.input == question_input
    assert completed.execution.origin == "model"
    assert completed.execution.model_call.model_messages == audit.model_messages
    assert completed.execution.model_call.model_usage == audit.model_usage
    assert completed.execution.model_call.proposal == audit.proposal
    assert completed.result.context == completed.execution.context


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("schema_version", ["current", "saved-v1"])
async def test_span_proposal_manifest_mapping_and_owned_passage_survive_committed_publication(
    published_input, assessment_repository, get_session, schema_version
):
    """A v1 batch saved its schema with class docstrings and must stay readable."""
    from app.services.research_jobs.question_assessment.execution_records import (
        SuccessfulQuestionExecution,
    )

    inputs, job, packet, *_ = published_input
    configuration = initial_configuration()
    if schema_version == "saved-v1":
        configuration = saved_v1_configuration(configuration)
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=configuration
    )
    question_input = await inputs.get_for_research_job(job.id, job.user_id, "revenue")
    source = question_input.evidence[0].source
    prepared = prepare_span_input(
        question_input,
        {
            "E1": ChunkCitationSpans(
                version=STRUCTURAL_VERSION,
                document_sha256=source.document_sha256,
                chunk_sha256=source.chunk_content_sha256,
                section_path=source.section_path,
                spans=(
                    StructuralSpan(
                        "nearby_text", 0, len(source.content), source.content, 0
                    ),
                ),
            )
        },
    )
    span = next(item for item in prepared.manifest.spans if item.selectable)
    proposal = ProposedSpanQuestionAssessment.model_validate(
        {
            "status": "answered",
            "answer": span.text,
            "assessment_rationale": "The selected text supports the answer.",
            "missing_information": [],
            "limitations": [],
            "conflicts": [],
            "findings": [
                {"finding_ref": "F1", "statement": span.text, "passage_refs": ["P1"]}
            ],
            "passages": [
                {"passage_ref": "P1", "evidence_ref": "E1", "span_ids": [span.span_id]}
            ],
        }
    )
    assessment = resolve_question_assessment(
        question_input=question_input,
        proposal=proposal,
        prepared=prepared,
    )
    mapping = local_passage_mapping(
        question_input=question_input,
        proposal=proposal,
        assessment=assessment,
        prepared=prepared,
    )
    started = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)
    audit = SuccessfulQuestionExecution(
        configuration_digest=batch.configuration_digest,
        proposal=proposal,
        prepared_citation=saved_span_input(prepared),
        passage_ref_mapping=mapping,
        model_messages=({"kind": "response", "content": "span proposal"},),
        started_at=started,
        completed_at=started + timedelta(seconds=1),
    )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    versions = SUPPORTED_ASSESSMENT_VERSIONS
    published = await QuestionAssessmentSetRepository(
        get_session, assessment_repository
    ).publish(job.id, job.user_id, batch.id, supported_versions=versions)
    assert published is not None
    await get_session.commit()
    sessions = async_sessionmaker(bind=get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        owned = QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, sessions)
        )
        recovered = await owned.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=versions
        )
        passage = await owned.get_cited_passage(
            job.id,
            job.user_id,
            batch.id,
            completed.result.passages[0].passage_id,
            supported_versions=versions,
        )
    assert recovered == published
    assert passage == completed.result.passages[0]
    assert recovered.assessments[0].passages[0].exact_excerpt == span.text


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_assessment_read_recovers_completion_published_during_input_validation(
    cited_completion, assessment_repository, get_session, monkeypatch
):
    job, batch, _, assessment, audit = cited_completion
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert claim is not None
    await get_session.commit()
    sessions = async_sessionmaker(bind=get_session.bind.engine, expire_on_commit=False)
    execution_read = asyncio.Event()
    publication_committed = asyncio.Event()
    async with sessions() as session:
        reader = QuestionAssessmentRepository(session, sessions)
        validate_input = reader._validate_authoritative_input

        async def pause_after_execution_read(question_input):
            await validate_input(question_input)
            execution_read.set()
            await publication_committed.wait()

        monkeypatch.setattr(
            reader, "_validate_authoritative_input", pause_after_execution_read
        )
        read_task = asyncio.create_task(
            reader.get_assessment(job.id, job.user_id, batch.id, "revenue")
        )
        try:
            # Generous waits only bound a hang; the events order the race.
            await asyncio.wait_for(execution_read.wait(), timeout=60)
            completed = await assessment_repository.complete_cited_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=claim.token,
                assessment=assessment,
                audit=audit,
            )
            await get_session.commit()
            publication_committed.set()
            recovered = await asyncio.wait_for(read_task, timeout=60)
        finally:
            read_task.cancel()
            await asyncio.gather(read_task, return_exceptions=True)
        assert recovered == completed


async def test_completed_publication_rows_are_immutable_and_reject_mismatched_links(
    cited_completion, assessment_repository, get_session, subtests
):
    job, batch, _, assessment, audit = cited_completion
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    passage = completed.result.passages[0]
    citation = {
        "id": passage.passage_id,
        "assessment_id": completed.id,
        "position": 0,
        "packet_id": passage.packet_id,
        "chunk_id": passage.source.chunk_id,
        "chunking_operation_id": passage.source.operation_id,
        "document_id": passage.source.document_id,
        "snapshot": passage.model_dump(mode="json"),
    }
    guarded = {
        # A fresh identity/position must not let a citation escape its output.
        "append_citation": (
            insert(QuestionCitedPassage).values(
                {**citation, "id": uuid4(), "position": 2}
            ),
            None,
        ),
    }
    for model, identity in (
        (QuestionAssessment, completed.id),
        (QuestionExecution, completed.execution.id),
        (QuestionAssessmentBatch, batch.id),
    ):
        guarded[f"delete-{model.__name__}"] = (
            delete(model).where(model.id == identity),
            "immutable",
        )
    for model in (
        QuestionCitedPassage,
        QuestionEvidenceFinding,
        QuestionFindingPassage,
    ):
        owned = model.assessment_id == completed.id
        guarded[f"update-{model.__name__}"] = (
            update(model).where(owned).values(position=5),
            "immutable",
        )
        guarded[f"delete-{model.__name__}"] = (delete(model).where(owned), "immutable")
    for field, value in (
        ("packet_id", uuid4()),
        ("chunk_id", "unknown"),
        ("chunking_operation_id", uuid4()),
        ("document_id", 999999),
    ):
        guarded[f"mismatched-{field}"] = (
            insert(QuestionCitedPassage).values({**citation, field: value}),
            "authoritative source links",
        )

    for name, (statement, message) in guarded.items():
        with subtests.test(statement=name):
            with pytest.raises(IntegrityError, match=message):
                async with get_session.begin_nested():
                    await get_session.execute(statement)

    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


async def test_retained_assessment_prevents_removing_its_evidence(
    cited_completion, assessment_repository, get_session, subtests
):
    job, batch, question_input, assessment, audit = cited_completion
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    passage = completed.result.passages[0]
    sets = QuestionAssessmentSetRepository(get_session, assessment_repository)
    versions = SUPPORTED_VERSIONS
    ready = await sets.publish(
        job.id, job.user_id, batch.id, supported_versions=versions
    )
    assert ready is not None
    job.status = "completed"
    await get_session.commit()
    predicates = {
        SecEvidencePacket: SecEvidencePacket.id == batch.context.packet_id,
        SecEvidencePacketQuery: SecEvidencePacketQuery.packet_id
        == batch.context.packet_id,
        SecEvidencePacketCitation: SecEvidencePacketCitation.packet_id
        == batch.context.packet_id,
        RegulatoryFilingChunks: RegulatoryFilingChunks.chunk_id
        == passage.source.chunk_id,
        RegulatoryFilingChunkingOperation: RegulatoryFilingChunkingOperation.id
        == passage.source.operation_id,
        SecFilingDocument: SecFilingDocument.id == passage.source.document_id,
        Document: Document.id == passage.source.document_id,
        SecFilingProcessingJobDocument: SecFilingProcessingJobDocument.processing_job_id
        == question_input.processing_job_id,
        SecFilingProcessingJob: SecFilingProcessingJob.id
        == question_input.processing_job_id,
        ResearchJob: ResearchJob.id == job.id,
    }
    for model, predicate in predicates.items():
        with subtests.test(model=model.__name__):
            with pytest.raises(IntegrityError):
                async with get_session.begin_nested():
                    await get_session.execute(delete(model).where(predicate))
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )
    assert (
        await sets.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=versions
        )
        == ready
    )


async def test_assessment_pin_prevents_rewriting_or_appending_packet_content(
    cited_completion, assessment_repository, get_session, subtests
):
    job, batch, *_ = cited_completion
    packet_id = batch.context.packet_id
    retained = {}
    for model in (SecEvidencePacketQuery, SecEvidencePacketCitation):
        row = (
            (
                await get_session.execute(
                    select(model.__table__).where(model.packet_id == packet_id)
                )
            )
            .mappings()
            .one()
        )
        retained[model] = {key: value for key, value in row.items() if key != "id"}
    statements = {
        "rewrite-packet": update(SecEvidencePacket)
        .where(SecEvidencePacket.id == packet_id)
        .values(rrf_k=99),
        "rewrite-query": update(SecEvidencePacketQuery)
        .where(SecEvidencePacketQuery.packet_id == packet_id)
        .values(query_snapshot={"query": "changed"}),
        "rewrite-citation": update(SecEvidencePacketCitation)
        .where(SecEvidencePacketCitation.packet_id == packet_id)
        .values(citation_snapshot={"content": "changed"}),
        "append-query": insert(SecEvidencePacketQuery).values(
            {
                **retained[SecEvidencePacketQuery],
                "position": 1,
                "query_id": "extra-query",
            }
        ),
        "append-citation": insert(SecEvidencePacketCitation).values(
            {**retained[SecEvidencePacketCitation], "rank": 1}
        ),
    }

    for name, statement in statements.items():
        with subtests.test(statement=name):
            with pytest.raises(IntegrityError, match="retained"):
                async with get_session.begin_nested():
                    await get_session.execute(statement)

    pinned = await assessment_repository.ensure_batch(job.id, job.user_id, packet_id)
    assert pinned == batch


@pytest.mark.parametrize("cleanup", ["packet", "query", "citation"])
async def test_unpinned_packet_and_unreferenced_source_evidence_remain_cleanable(
    published_input, get_session, cleanup
):
    _, job, packet, chunk, document = published_input
    document_identity = (
        document.cik,
        document.accession_number,
        document.document_name,
    )
    chunk_id, operation_id, document_id = (
        chunk.chunk_id,
        chunk.chunking_operation_id,
        document.id,
    )
    if cleanup != "packet":
        model = (
            SecEvidencePacketQuery if cleanup == "query" else SecEvidencePacketCitation
        )
        await get_session.execute(delete(model).where(model.packet_id == packet.id))
    await get_session.execute(
        delete(SecEvidencePacket).where(SecEvidencePacket.id == packet.id)
    )
    job.sec_filing_processing_job_id = None
    await get_session.flush()
    await get_session.execute(
        delete(SecFilingProcessingJob).where(
            SecFilingProcessingJob.id == packet.processing_job_id
        )
    )
    await get_session.execute(delete(Document).where(Document.id == document_id))
    await get_session.commit()

    assert (
        await SecFilingDocumentRepository(get_session).get_by_identity(
            *document_identity
        )
        is None
    )
    assert await get_session.get(Document, document_id) is None
    assert (
        await get_session.get(RegulatoryFilingChunkingOperation, operation_id) is None
    )
    assert (
        await get_session.scalar(
            select(RegulatoryFilingChunks).where(
                RegulatoryFilingChunks.chunk_id == chunk_id
            )
        )
        is None
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_packet_cleanup_waits_for_concurrent_assessment_pin_and_then_rejects_it(
    published_input, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    job_id, user_id, packet_id = job.id, job.user_id, packet.id
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    cleanup_started = asyncio.Event()
    cleanup_pid = None

    async def cleanup_query():
        nonlocal cleanup_pid
        async with sessions() as session:
            cleanup_pid = await session.scalar(select(func.pg_backend_pid()))
            cleanup_started.set()
            await session.execute(
                delete(SecEvidencePacketQuery).where(
                    SecEvidencePacketQuery.packet_id == packet_id
                )
            )
            await session.commit()

    async with sessions() as pin_session:
        repository = QuestionAssessmentRepository(pin_session, sessions)
        batch = await repository.ensure_batch(
            job_id, user_id, packet_id, configuration=assessment_configuration
        )
        cleanup = asyncio.create_task(cleanup_query())
        try:
            await cleanup_started.wait()
            # Observe the database lock, not a timing assumption about the worker.
            async with asyncio.timeout(5):
                while not await get_session.scalar(
                    select(func.cardinality(func.pg_blocking_pids(cleanup_pid)))
                ):
                    await asyncio.sleep(0.01)
            await pin_session.commit()
            with pytest.raises(IntegrityError, match="retained"):
                await asyncio.wait_for(cleanup, timeout=5)
        finally:
            if not cleanup.done():
                cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)

    inputs, *_ = published_input
    recovered_input = await inputs.get_for_research_job(job_id, user_id, "revenue")
    assert recovered_input.evidence[0].source.content == "Revenue grew 20%"
    assert (
        await QuestionAssessmentRepository(get_session, sessions).ensure_batch(
            job_id, user_id, packet_id
        )
        == batch
    )


async def test_matching_retry_keeps_all_output_identities_and_rejects_different_result_or_audit(
    cited_completion, assessment_repository, proposal, subtests
):
    job, batch, question_input, assessment, audit = cited_completion
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    first = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    second = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    assert second == first
    changed, changed_audit = cited_result(
        question_input,
        {**proposal, "answer": "A different assessment of growth."},
        batch.configuration_digest,
    )
    with pytest.raises(ValueError, match="Conflicting"):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
            assessment=changed,
            audit=changed_audit,
        )
    audit_changes = {
        "model_usage": {"input_tokens": 101, "output_tokens": 20},
        "provider_latency_ms": 13.5,
        "model_messages": ({"kind": "response", "content": "other"},),
        "completed_at": audit.completed_at + timedelta(seconds=1),
    }
    for field, value in audit_changes.items():
        with subtests.test(audit_field=field):
            with pytest.raises(ValueError, match="Conflicting"):
                await assessment_repository.complete_cited_question(
                    job.id,
                    job.user_id,
                    batch.id,
                    "revenue",
                    claim_token=test_token,
                    assessment=assessment,
                    audit=audit.model_copy(update={field: value}),
                )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == first
    )


async def test_publication_rejects_unowned_or_mismatched_relationships(
    cited_completion,
    assessment_repository,
    get_session,
    other_research_job_id,
    subtests,
):
    job, batch, _, assessment, audit = cited_completion
    job_id, user_id = job.id, job.user_id
    test_token = await completion_token(
        assessment_repository, job_id, user_id, batch.id, "revenue"
    )
    other_job = await get_session.get(ResearchJob, other_research_job_id)
    changes = {
        "owner": ({"user_id": uuid4()}, PermissionError),
        "batch": ({"batch_id": uuid4()}, ValueError),
        "job": (
            {"research_job_id": other_job.id, "user_id": other_job.user_id},
            ValueError,
        ),
        "question": ({"question_id": "unknown"}, ValueError),
    }

    for change, (overrides, error) in changes.items():
        arguments = {
            "research_job_id": job_id,
            "user_id": user_id,
            "batch_id": batch.id,
            "question_id": "revenue",
            **overrides,
        }
        with subtests.test(change=change):
            with pytest.raises(error):
                async with get_session.begin_nested():
                    await assessment_repository.complete_cited_question(
                        **arguments,
                        claim_token=test_token,
                        assessment=assessment,
                        audit=audit,
                    )
            assert (
                await assessment_repository.get_assessment(
                    job_id, user_id, batch.id, "revenue"
                )
                is None
            )


async def test_failed_support_insert_leaves_no_assessment_execution_or_orphan_citations(
    cited_completion, assessment_repository, get_session
):
    job, batch, _, assessment, audit = cited_completion
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    await get_session.execute(
        text("""
        CREATE FUNCTION fail_question_support() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'test support failure' USING ERRCODE = '23514'; END; $$
    """)
    )
    await get_session.execute(
        text("""
        CREATE TRIGGER fail_question_support BEFORE INSERT ON gold_question_finding_passages
        FOR EACH ROW EXECUTE FUNCTION fail_question_support()
    """)
    )
    with pytest.raises(IntegrityError, match="test support failure"):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
            assessment=assessment,
            audit=audit,
        )
    await get_session.execute(
        text("DROP TRIGGER fail_question_support ON gold_question_finding_passages")
    )
    await get_session.execute(text("DROP FUNCTION fail_question_support()"))
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )
    for model in (
        QuestionCitedPassage,
        QuestionEvidenceFinding,
        QuestionFindingPassage,
    ):
        assert (
            await get_session.scalar(
                select(model).where(model.assessment_id == assessment.assessment_id)
            )
            is None
        )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    assert completed.id == assessment.assessment_id


@pytest.mark.parametrize(
    "change",
    ["reporting_period", "chunk_text", "ticker"],
)
async def test_recovery_detects_changes_to_authoritative_sources_or_job_identity(
    cited_completion, assessment_repository, published_input, get_session, change
):
    job, batch, _, assessment, audit = cited_completion
    await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    _, _, _, chunk, document = published_input
    if change == "reporting_period":
        document.submission_metadata = {
            **document.submission_metadata,
            "report_date": "2023-12-31",
        }
    elif change == "chunk_text":
        chunk.chunk_content = "Revenue grew 30%"
    else:
        job.ticker = "MSFT"
    await get_session.flush()
    with pytest.raises(ValueError):
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )


async def test_terminal_job_allows_audit_reads_but_rejects_cited_writes(
    cited_completion, assessment_repository, get_session
):
    job, batch, _, assessment, audit = cited_completion
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    job.status = "completed"
    await get_session.flush()
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )
    with pytest.raises(ValueError, match="Terminal"):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
            assessment=assessment,
            audit=audit,
        )


async def test_conflicting_judgment_retains_its_passage_references(
    cited_completion, assessment_repository, proposal
):
    job, batch, question_input, *_ = cited_completion
    assessment, audit = cited_result(
        question_input,
        {
            **proposal,
            "status": "conflicting_evidence",
            "conflicts": [
                {
                    "description": "Illustrative unresolved conflict",
                    "passage_refs": ["metric", "value"],
                    "resolved": False,
                    "explanation": "Insufficient context to resolve.",
                }
            ],
        },
        batch.configuration_digest,
    )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    assert completed.result.conflicts[0].passage_ids == tuple(
        p.passage_id for p in completed.result.passages
    )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


@pytest.mark.parametrize("published_input", ["multi"], indirect=True)
async def test_support_across_stored_chunks_keeps_separate_citation_ranges(
    cited_completion, assessment_repository, proposal
):
    job, batch, question_input, *_ = cited_completion
    payload = proposal
    payload["passages"].append(
        {
            "passage_ref": "period",
            "evidence_ref": "E2",
            "exact_excerpt": "FY2024",
        }
    )
    payload["findings"][0]["passage_refs"] = ("metric", "value", "period")
    assessment, audit = cited_result(
        question_input, payload, batch.configuration_digest
    )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
        assessment=assessment,
        audit=audit,
    )
    assert len({p.source.chunk_id for p in completed.result.passages}) == 2
    assert completed.result.passages[2].exact_excerpt == "FY2024"
    assert (
        completed.result.passages[2].start_offset,
        completed.result.passages[2].end_offset,
    ) == (0, 6)
    assert completed.result.findings[0].passage_ids == tuple(
        p.passage_id for p in completed.result.passages
    )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


async def test_database_rejects_completed_execution_for_a_question_outside_its_batch(
    cited_completion, get_session
):
    _, batch, question_input, _, audit = cited_completion
    execution_id, attempt_id = uuid4(), uuid4()
    context = batch.context.model_copy(
        update={"question_execution_id": execution_id, "attempt_id": attempt_id}
    )
    with pytest.raises(IntegrityError, match="pinned input"):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(QuestionExecution).values(
                    id=execution_id,
                    attempt_id=attempt_id,
                    batch_id=batch.id,
                    question_id="another-question",
                    status="completed",
                    origin="model",
                    input_digest=question_input.content_digest,
                    input_snapshot=question_input.model_dump(mode="json"),
                    run_context=context.model_dump(mode="json"),
                    started_at=audit.started_at,
                    completed_at=audit.completed_at,
                    model_messages=list(audit.model_messages),
                    proposal_snapshot=audit.proposal.model_dump(mode="json"),
                )
            )
