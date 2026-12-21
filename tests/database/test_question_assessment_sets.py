"""Complete assessment publication and owned synthesis handoff reads."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import insert, text, update, delete
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionFailure,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    SecQuestionAssessmentSetExecutor,
)
from app.services.research_jobs.question_assessment.store import (
    SessionAssessmentBatchStore,
)
from app.services.research_jobs.question_assessment.citations import (
    SUPPORTED_ASSESSMENT_VERSIONS,
)
from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.research_memo.inputs import assemble_memo_input
from database.research_jobs.models import ResearchJob
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionAssessmentSet,
    QuestionExecution,
)

from claim_helpers import completion_token, session_question_runner
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)


import assessment_publication_fixtures

SUPPORTED_VERSIONS = assessment_publication_fixtures.SUPPORTED_VERSIONS
complete_cited = assessment_publication_fixtures.complete_cited
completed_batch = assessment_publication_fixtures.completed_batch


@pytest.fixture
def set_repository(get_session, assessment_repository):
    return QuestionAssessmentSetRepository(get_session, assessment_repository)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_set_is_readable_only_after_complete_publication(
    published_input, assessment_repository, assessment_configuration, set_repository
):
    # Arrange
    _, job, packet, *_ = published_input
    historical = assessment_configuration.model_dump(exclude={"content_digest"})
    historical.update(
        schema_version="empty-evidence/v1", validator_version="empty-evidence/v1"
    )
    batch = await assessment_repository.ensure_batch(
        job.id,
        job.user_id,
        packet.id,
        configuration=AssessmentConfiguration.model_validate(historical),
    )

    # Act
    missing_work = await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    completed = await assessment_repository.complete_empty_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
    )
    unpublished = await set_repository.get_for_research_job(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    ready = await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    recovered = await set_repository.get_for_research_job(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )

    # Assert
    assert missing_work is None
    assert unpublished is None
    assert ready is not None
    assert ready.context == batch.context
    assert ready.assessments[0].assessment_id == completed.id
    assert (
        ready.assessments[0].question.answer_guidance
        == "Describe the reporting period."
    )
    assert ready.assessments[0].status == "insufficient_evidence"
    assert ready.assessments[0].answer is None
    assert (
        ready.assessments[0].missing_information == completed.result.missing_information
    )
    assert recovered == ready


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_batch_executor_persists_empty_question_and_publishes_complete_set(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    executor = SecQuestionAssessmentSetExecutor(
        SessionAssessmentBatchStore(sessions), session_question_runner(sessions)
    )

    def unexpected_request(messages, info):
        pytest.fail("Empty evidence must not call the model")

    with question_agent.override(model=FunctionModel(unexpected_request)):
        ready = await executor.execute(job.id, job.user_id, batch.id)

    assert ready.context.assessment_batch_id == batch.id
    assert [item.question.question_id for item in ready.assessments] == ["revenue"]
    assert ready.assessments[0].status == "insufficient_evidence"
    async with sessions() as session:
        assessments = QuestionAssessmentRepository(session, sessions)
        persisted = await QuestionAssessmentSetRepository(
            session, assessments
        ).get_for_research_job(
            job.id,
            job.user_id,
            batch.id,
            supported_versions=SUPPORTED_ASSESSMENT_VERSIONS,
        )
        completed = await assessments.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
    assert persisted == ready
    assert completed.execution.origin == "deterministic_empty_evidence"
    assert completed.execution.model_call is None


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_poor_coverage_publishes_in_pinned_order_and_recovers_citations(
    completed_batch, set_repository, get_session
):
    # Arrange: completed in outlook, risk, revenue order.
    job, batch, (revenue, risk, outlook) = completed_batch

    # Act
    ready = await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with sessions() as session:
        repository = QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, sessions)
        )
        recovered = await repository.publish(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        passage = await repository.get_cited_passage(
            job.id,
            job.user_id,
            batch.id,
            revenue.result.passages[0].passage_id,
            supported_versions=SUPPORTED_VERSIONS,
        )

    # Assert
    assert recovered == ready
    assert [(a.question.question_id, a.status) for a in ready.assessments] == [
        ("revenue", "partial"),
        ("risk", "insufficient_evidence"),
        ("outlook", "conflicting_evidence"),
    ]
    assert ready.assessments[0] == revenue.result
    assert ready.assessments[1].assessment_id == risk.id
    assert ready.assessments[2] == outlook.result
    assert passage == revenue.result.passages[0]


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize("status", ["running", "failed"])
async def test_unfinished_or_failed_work_does_not_publish_readiness(
    published_input,
    assessment_repository,
    assessment_configuration,
    set_repository,
    get_session,
    status,
):
    # Arrange
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    if status == "failed":
        now = datetime.now(timezone.utc)
        await assessment_repository.record_failed_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=claim.token,
            failure=QuestionExecutionFailure(
                failure_type="provider_failure",
                error_type="ModelHTTPError",
                message="Provider returned HTTP 400.",
                started_at=now,
                completed_at=now,
                provider_retry_count=0,
                output_retry_count=0,
                provider_latency_ms=0,
                attempts=(),
            ),
        )

    # Act
    ready = await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    recovered = await set_repository.get_for_research_job(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )

    # Assert
    assert ready is None
    assert recovered is None


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_set_and_citation_reads_reject_unknown_and_cross_job_references(
    completed_batch, set_repository, get_session, other_research_job_id
):
    # Arrange
    job, batch, (revenue, _, _) = completed_batch
    await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    other_job = await get_session.get(ResearchJob, other_research_job_id)
    passage_id = revenue.result.passages[0].passage_id

    # Act / Assert
    with pytest.raises(PermissionError):
        await set_repository.get_for_research_job(
            job.id, other_job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    with pytest.raises(ValueError, match="does not belong"):
        await set_repository.publish(
            other_job.id,
            other_job.user_id,
            batch.id,
            supported_versions=SUPPORTED_VERSIONS,
        )
    with pytest.raises(ValueError, match="does not belong"):
        await set_repository.get_cited_passage(
            other_job.id,
            other_job.user_id,
            batch.id,
            passage_id,
            supported_versions=SUPPORTED_VERSIONS,
        )
    with pytest.raises(ValueError, match="does not belong"):
        await set_repository.get_for_research_job(
            job.id, job.user_id, uuid4(), supported_versions=SUPPORTED_VERSIONS
        )
    with pytest.raises(ValueError, match="does not belong"):
        await set_repository.get_cited_passage(
            job.id,
            job.user_id,
            batch.id,
            uuid4(),
            supported_versions=SUPPORTED_VERSIONS,
        )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_publication_and_reads_reject_incompatible_or_corrupt_retained_sets(
    completed_batch, set_repository, get_session, subtests
):
    # Arrange
    job, batch, (revenue, _, _) = completed_batch
    job_id, user_id = job.id, job.user_id
    ready = await set_repository.publish(
        job_id, user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )

    async def without_guards(table):
        await get_session.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))

    async def unknown_question():
        await get_session.execute(
            insert(QuestionExecution).values(
                id=uuid4(),
                attempt_id=uuid4(),
                batch_id=batch.id,
                question_id="unknown",
                status="pending",
                origin="model",
                input_digest=revenue.execution.input.content_digest,
                input_snapshot=revenue.execution.input.model_dump(mode="json"),
                run_context=revenue.execution.context.model_dump(mode="json"),
            )
        )

    async def missing_output():
        await without_guards("gold_question_assessments")
        await get_session.execute(
            delete(QuestionAssessment).where(QuestionAssessment.id == revenue.id)
        )

    async def configuration():
        await without_guards("gold_question_assessment_batches")
        await get_session.execute(
            update(QuestionAssessmentBatch)
            .where(QuestionAssessmentBatch.id == batch.id)
            .values(
                configuration_snapshot=batch.configuration.model_dump(
                    mode="json", exclude={"content_digest"}
                )
            )
        )

    async def manifest():
        await without_guards("gold_question_assessment_sets")
        await get_session.execute(
            update(QuestionAssessmentSet)
            .where(QuestionAssessmentSet.id == ready.id)
            .values(
                assessment_ids=list(
                    reversed([str(a.assessment_id) for a in ready.assessments])
                )
            )
        )

    async def unchanged():
        pass

    corruptions = {
        "unknown_question": (unknown_question, SUPPORTED_VERSIONS),
        "missing_output": (missing_output, SUPPORTED_VERSIONS),
        "configuration": (configuration, SUPPORTED_VERSIONS),
        "manifest": (manifest, SUPPORTED_VERSIONS),
        "unsupported_versions": (unchanged, frozenset()),
    }

    # Act / Assert
    for name, (corrupt, versions) in corruptions.items():
        with subtests.test(corruption=name):
            savepoint = await get_session.begin_nested()
            try:
                await corrupt()
                with pytest.raises(ValueError):
                    await set_repository.publish(
                        job_id, user_id, batch.id, supported_versions=versions
                    )
                with pytest.raises(ValueError):
                    await set_repository.get_for_research_job(
                        job_id, user_id, batch.id, supported_versions=versions
                    )
            finally:
                await savepoint.rollback()
                get_session.expire_all()

    # Each corruption was isolated: the retained set still reads cleanly.
    assert (
        await set_repository.get_for_research_job(
            job_id, user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        == ready
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_concurrent_publication_recovers_one_identity_and_order(
    completed_batch, get_session
):
    # Arrange
    job, batch, _ = completed_batch
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def publish():
        async with sessions() as session:
            repository = QuestionAssessmentSetRepository(
                session, QuestionAssessmentRepository(session, sessions)
            )
            result = await repository.publish(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )
            await session.commit()
            return result

    # Act
    first, second = await asyncio.gather(publish(), publish())
    recovered = await publish()

    # Assert
    assert first == second == recovered
    assert [a.question.question_id for a in first.assessments] == [
        "revenue",
        "risk",
        "outlook",
    ]


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_memo_input_carries_all_published_assessments_and_full_passage_context(
    completed_batch, set_repository
):
    job, batch, (revenue, _, _) = completed_batch
    ready = await set_repository.publish(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )

    inputs = assemble_memo_input(
        ready,
        research_job_id=job.id,
        user_id=job.user_id,
        batch_id=batch.id,
        assessment_set_id=ready.id,
    )
    passage = inputs.allowed_passages[revenue.result.passages[0].passage_id]

    assert [a.question.question_id for a in inputs.assessments] == [
        "revenue",
        "risk",
        "outlook",
    ]
    assert [a.status for a in inputs.assessments] == [
        "partial",
        "insufficient_evidence",
        "conflicting_evidence",
    ]
    assert inputs.assessments[2].conflicts == ready.assessments[2].conflicts
    assert (
        inputs.assessments[0].missing_information
        == ready.assessments[0].missing_information
    )
    assert passage == revenue.result.passages[0]
    assert passage.exact_excerpt == "Revenue"
    assert passage.source.content == "Revenue grew 20%"
    assert passage.source.reporting_period.isoformat() == "2024-12-31"
    assert passage.source.source_url == "https://www.sec.gov/Archives/filing.htm"
    assert (
        passage.source.chunking_policy
        == revenue.result.passages[0].source.chunking_policy
    )
    surrounding = inputs.allowed_passages[ready.assessments[2].passages[0].passage_id]
    assert surrounding.exact_excerpt == "Revenue"
    assert surrounding.source.content == "Revenue grew 20%"
