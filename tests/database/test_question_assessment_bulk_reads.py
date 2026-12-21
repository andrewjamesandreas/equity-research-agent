"""Authoritative publication reads retain validation with bounded database work."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from database import model_registry  # noqa: F401
from database.research_jobs.models import ResearchJob
from app.services.research_jobs.sec_evidence.retrieval import EvidenceQueryOutcome
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
)
from database.question_assessment.models import QuestionExecution
from assessment_publication_fixtures import SUPPORTED_VERSIONS, cited_result


def growth_proposal():
    return {
        "status": "partial",
        "answer": "Revenue grew 20%.",
        "assessment_rationale": "Growth is reported without a period.",
        "missing_information": ["Reporting period is missing."],
        "limitations": ["Only selected evidence is available."],
        "conflicts": [],
        "findings": [
            {
                "finding_ref": "growth",
                "statement": "Revenue grew 20%.",
                "passage_refs": ["reported"],
            }
        ],
        "passages": [
            {
                "passage_ref": "reported",
                "evidence_ref": "E1",
                "exact_excerpt": "Revenue grew 20%",
            }
        ],
    }


@contextmanager
def counted_statements(session):
    statements = []

    def count(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = session.bind.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", count)


@pytest.fixture
async def scaled_publication(
    request, published_input, get_session, assessment_configuration
):
    """Publish mixed cited/empty results over one real retained source."""
    question_count = request.param
    _, template_job, template_packet, _, document = published_input
    sessions = async_sessionmaker(
        get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    packets = SecEvidencePacketRepository(get_session, sessions)
    registered = await packets.get_pinned_configuration(
        template_job.id, template_job.user_id
    )
    payload = registered.configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["configuration_id"] = f"bulk-read-{uuid4()}"
    payload["execution_settings"]["question_set"] = {
        "set_id": "bulk-read",
        "version": "v1",
        "questions": [
            {
                "question_id": f"question-{index}",
                "category": "business",
                "research_question": f"What supports question {index}?",
                "answer_guidance": "Retain exact reported growth and any missing period.",
                "queries": [
                    {
                        "question_id": f"question-{index}",
                        "query_id": f"query-{index}",
                        "query": "revenue growth",
                        "result_limit": 1,
                    }
                ],
            }
            for index in range(question_count)
        ],
    }
    configuration = SecRetrievalConfiguration.model_validate(payload)
    record = await SecRetrievalConfigurationRepository(get_session).register(
        configuration, owner_user_id=None
    )
    job = ResearchJob(
        user_id=template_job.user_id,
        ticker="AAPL",
        sec_retrieval_configuration_id=record.id,
    )
    get_session.add(job)
    await get_session.flush()
    settings = configuration.execution_settings
    processing = SecFilingProcessingJob(
        research_job_id=job.id,
        ticker=job.ticker,
        filing_selection_policy={},
        chunking_policy=settings.chunking_policy.model_dump(mode="json"),
        embedding_policy=settings.embedding_policy.model_dump(mode="json"),
        status=SecFilingProcessingJobStatus.COMPLETED,
        selected_document_count=1,
    )
    get_session.add(processing)
    await get_session.flush()
    job.sec_filing_processing_job_id = processing.id
    get_session.add(
        SecFilingProcessingJobDocument(
            processing_job_id=processing.id,
            filing_document_id=document.id,
            cik=document.cik,
            accession_number=document.accession_number,
            document_name=document.document_name,
        )
    )
    await get_session.flush()
    if settings.latest_filings is not None:
        await SecRetrievalScopeRepository(get_session).ensure_for_research_job(
            job.id, job.user_id
        )
    packet = await packets.publish(
        job.id,
        job.user_id,
        tuple(
            EvidenceQueryOutcome(
                f"query-{index}",
                template_packet.query_outcomes[0].results if index % 2 == 0 else (),
            )
            for index in range(question_count)
        ),
        configuration=record,
    )
    repository = QuestionAssessmentRepository(get_session, sessions)
    batch = await repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    proposal = growth_proposal()
    for index in reversed(range(question_count)):
        question_id = f"question-{index}"
        claim = await repository.claim_question(
            job.id, job.user_id, batch.id, question_id
        )
        assert claim is not None
        if index % 2:
            await repository.complete_empty_question(
                job.id, job.user_id, batch.id, question_id, claim_token=claim.token
            )
        else:
            assessment, audit = cited_result(
                claim.input, proposal, batch.configuration_digest
            )
            await repository.complete_cited_question(
                job.id,
                job.user_id,
                batch.id,
                question_id,
                claim_token=claim.token,
                assessment=assessment,
                audit=audit,
            )
    sets = QuestionAssessmentSetRepository(get_session, repository)
    ready = await sets.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    assert ready is not None
    return job, batch, ready, repository, sets


@pytest.mark.parametrize("published_input", ["empty", "full"], indirect=True)
async def test_completion_bounds_queries_and_retains_claimed_input(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    request,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert claim is not None
    proposal = growth_proposal()
    with counted_statements(get_session) as statements:
        if claim.input.evidence:
            assessment, audit = cited_result(
                claim.input, proposal, batch.configuration_digest
            )
            completed = await assessment_repository.complete_cited_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=claim.token,
                assessment=assessment,
                audit=audit,
            )
        else:
            completed = await assessment_repository.complete_empty_question(
                job.id, job.user_id, batch.id, "revenue", claim_token=claim.token
            )
    assert completed.execution.input == claim.input
    assert completed.execution.id == claim.execution_id
    assert completed.execution.attempt_id == claim.attempt_id
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )
    request.node.user_properties.append(("completion_sql", len(statements)))
    assert len(statements) <= 30


async def test_completion_rechecks_changed_sources_after_claim(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, _, document = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert claim is not None
    assessment, audit = cited_result(
        claim.input, growth_proposal(), batch.configuration_digest
    )
    document.source_url = "https://www.sec.gov/changed-after-claim.htm"
    await get_session.flush()

    with pytest.raises(ValueError):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=claim.token,
            assessment=assessment,
            audit=audit,
        )


# Ten mixed questions expose per-question query growth against the fixed bounds.
@pytest.mark.parametrize("scaled_publication", [10], indirect=True)
@pytest.mark.parametrize("published_input", ["full", "pinned"], indirect=True)
async def test_bulk_read_matches_single_results_and_bounds_query_growth(
    scaled_publication, get_session, request
):
    job, batch, expected, repository, sets = scaled_publication
    single = tuple(
        [
            await repository.get_assessment(
                job.id, job.user_id, batch.id, question.question_id
            )
            for question in batch.question_set.questions
        ]
    )
    with counted_statements(get_session) as statements:
        complete = await repository.get_complete_assessments(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    assert complete == (batch, single)
    assert len(statements) <= 19
    request.node.user_properties.append(("complete_assessments_sql", len(statements)))

    with counted_statements(get_session) as statements:
        recovered = await sets.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    assert recovered == expected
    assert [item.question.question_id for item in recovered.assessments] == [
        f"question-{index}" for index in range(len(single))
    ]
    assert [item.status for item in recovered.assessments] == [
        "partial" if index % 2 == 0 else "insufficient_evidence"
        for index in range(len(single))
    ]
    assert [item.exact_excerpt for item in recovered.assessments[0].passages] == [
        "Revenue",
        "grew",
        "20%",
    ]
    assert len(statements) <= 20
    request.node.user_properties.append(("complete_set_sql", len(statements)))


@pytest.mark.parametrize("scaled_publication", [1], indirect=True)
async def test_single_and_bulk_reads_reject_source_changes_in_same_transaction(
    scaled_publication, published_input, get_session
):
    job, batch, expected, repository, sets = scaled_publication
    assert (
        await sets.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        == expected
    )
    *_, document = published_input
    document.source_url = "https://www.sec.gov/changed-after-read.htm"
    await get_session.flush()

    with pytest.raises(ValueError):
        await sets.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    with pytest.raises(ValueError):
        await repository.get_assessment(job.id, job.user_id, batch.id, "question-0")


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("scaled_publication", [3], indirect=True)
async def test_bulk_read_rechecks_sources_after_commit_in_an_independent_session(
    scaled_publication, published_input, get_session
):
    job, batch, expected, _, sets = scaled_publication
    assert (
        await sets.get_for_research_job(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        == expected
    )
    await get_session.commit()
    *_, document = published_input
    document.source_url = "https://www.sec.gov/changed-between-transactions.htm"
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        fresh = QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, sessions)
        )
        with pytest.raises(ValueError):
            await fresh.get_for_research_job(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_bulk_read_handles_completion_between_statement_snapshots(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    monkeypatch,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert claim is not None
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    execution_read = asyncio.Event()
    publication_committed = asyncio.Event()
    async with sessions() as session:
        reader = QuestionAssessmentRepository(session, sessions)
        scalars = session.scalars

        async def pause_after_execution_read(statement, *args, **kwargs):
            result = await scalars(statement, *args, **kwargs)
            if (
                not execution_read.is_set()
                and statement.column_descriptions[0].get("entity") is QuestionExecution
            ):
                execution_read.set()
                await publication_committed.wait()
            return result

        monkeypatch.setattr(session, "scalars", pause_after_execution_read)
        task = asyncio.create_task(
            reader.get_complete_assessments(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )
        )
        try:
            # Generous waits only bound a hang; the events order the race.
            await asyncio.wait_for(execution_read.wait(), timeout=60)
            async with sessions() as writer_session:
                completed = await QuestionAssessmentRepository(
                    writer_session, sessions
                ).complete_empty_question(
                    job.id, job.user_id, batch.id, "revenue", claim_token=claim.token
                )
                await writer_session.commit()
            publication_committed.set()
            first = await asyncio.wait_for(task, timeout=60)
            if first is not None:
                assert first == (batch, (completed,))
            second = await reader.get_complete_assessments(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )
            assert second == (batch, (completed,))
        finally:
            publication_committed.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
