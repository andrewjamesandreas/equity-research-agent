"""Downstream setup matches real assessment publication without weakening guards."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import database.model_registry  # noqa: F401 -- Register the full FK graph for standalone execution.
from app.services.research_jobs.question_assessment.citations import (
    canonical_assessment_content,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)

from assessment_publication_fixtures import (
    SUPPORTED_VERSIONS,
    complete_batch_with_api,
    seed_completed_batch,
)

pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


def publication_contract(published, completions):
    """Keep exact evidence and usage; normalize only generated publication IDs."""
    return (
        published.question_set_digest,
        published.configuration_digest,
        tuple(
            (
                assessment.question.model_dump(mode="json"),
                assessment.input_digest,
                canonical_assessment_content(assessment),
                tuple(
                    passage.source.model_dump(mode="json")
                    for passage in assessment.passages
                ),
            )
            for assessment in published.assessments
        ),
        tuple(
            (
                completion.execution.input.model_dump(mode="json"),
                completion.execution.origin,
                _call_evidence(completion.execution.model_call),
            )
            for completion in completions
        ),
    )


def _call_evidence(call):
    """Keep a model call's transcript, usage and attempts, but not its timing."""
    if call is None:
        return None
    return (
        call.model_messages,
        call.model_usage,
        call.provider_latency_ms,
        call.provider_attempts,
    )


@pytest.mark.parametrize(
    "published_input", ["empty", "full", "recovery"], indirect=True
)
async def test_seeded_assessment_publication_matches_owned_api_and_committed_reads(
    get_session,
    published_input,
    assessment_repository,
    assessment_configuration,
    sec_retrieval_configuration,
):
    repository = QuestionAssessmentSetRepository(get_session, assessment_repository)
    async with get_session.begin_nested() as savepoint:
        job, seeded_batch, _ = await seed_completed_batch(
            get_session,
            published_input,
            assessment_configuration,
            sec_retrieval_configuration.execution_settings.chunking_policy,
        )
        seeded = await repository.publish(
            job.id, job.user_id, seeded_batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        _, seeded_completions = await assessment_repository.get_complete_assessments(
            job.id, job.user_id, seeded_batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        expected = publication_contract(seeded, seeded_completions)
        await savepoint.rollback()

    job, api_batch, _ = await complete_batch_with_api(
        published_input, assessment_repository, assessment_configuration
    )
    api_publication = await repository.publish(
        job.id, job.user_id, api_batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    _, api_completions = await assessment_repository.get_complete_assessments(
        job.id, job.user_id, api_batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    assert publication_contract(api_publication, api_completions) == expected
    await get_session.commit()

    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        recovered = await QuestionAssessmentSetRepository(
            session, QuestionAssessmentRepository(session, sessions)
        ).get_for_research_job(
            job.id, job.user_id, api_batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    assert recovered == api_publication
