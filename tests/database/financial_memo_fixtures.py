"""Committed financial memo scenarios through owned publication APIs.

Use ``published_input`` to choose empty, cited, or comprehensive SEC evidence,
and ``selected`` to choose an explicit empty Peer Set or full peer/gap evidence.
Every publication and memo operation uses real PostgreSQL guards and commits.
Jobs run the executable workflow unless a test selects a historical one.
"""

from uuid import uuid4

import pytest
from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.citations import (
    SUPPORTED_ASSESSMENT_VERSIONS,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.inputs import (
    assemble_memo_input,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
    initial_financial_configuration,
)
from database.research_jobs.models import ResearchJobWorkflowVersion
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.crud.research_memo.research_memos import ResearchMemoRepository
from database.research_memo.models import ResearchMemoRun

import financial_publication_fixtures
import assessment_publication_fixtures

selected = financial_publication_fixtures.selected
SUPPORTED_VERSIONS = SUPPORTED_ASSESSMENT_VERSIONS


@pytest.fixture
def assessment_configuration():
    """Assess with span citations, which every runnable memo writer requires."""
    return initial_configuration()


@pytest.fixture
def research_job_workflow_version(request):
    return getattr(request, "param", ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2)


@pytest.fixture
async def completed_batch(
    published_input,
    assessment_repository,
    assessment_configuration,
    sec_retrieval_configuration,
    get_session,
    request,
):
    scenario = getattr(request, "param", "seeded")
    if scenario == "api":
        return await assessment_publication_fixtures.complete_batch_with_api(
            published_input, assessment_repository, assessment_configuration
        )
    if scenario != "seeded":
        raise ValueError(f"Unknown memo assessment setup: {scenario}")
    return await assessment_publication_fixtures.seed_completed_batch(
        get_session,
        published_input,
        assessment_configuration,
        sec_retrieval_configuration.execution_settings.chunking_policy,
    )


@pytest.fixture
def set_repository(get_session, assessment_repository):
    return QuestionAssessmentSetRepository(get_session, assessment_repository)


@pytest.fixture
def valid_research_job_id(completed_batch):
    return completed_batch[0].id


@pytest.fixture
async def publications(selected, completed_batch, set_repository, get_session, request):
    publish, job_id, user_id, _ = selected
    _, batch, _ = completed_batch
    scenario = getattr(request, "param", "ready")
    assessments = None
    if scenario != "missing_assessments":
        assessments = await set_repository.publish(
            job_id, user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    await get_session.commit()
    financial = (
        None if scenario == "missing_financial" else await publish(job_id, user_id)
    )
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    scope = {
        "research_job_id": job_id,
        "user_id": user_id,
        "batch_id": batch.id,
        "assessment_set_id": assessments.id if assessments else uuid4(),
        "financial_analysis_set_id": financial.id if financial else uuid4(),
    }
    return scope, assessments, financial, sessions


configuration = initial_financial_configuration


def repository(session, sessions, supported_versions=SUPPORTED_VERSIONS):
    assessments = QuestionAssessmentRepository(session, sessions)
    return ResearchMemoRepository(
        session,
        QuestionAssessmentSetRepository(session, assessments),
        supported_versions=supported_versions,
    )


def memo_input(publications):
    """Assemble the SEC-only input the memo claim path reads from publications."""
    scope, assessments, _, _ = publications
    selection = {k: v for k, v in scope.items() if k != "financial_analysis_set_id"}
    return assemble_memo_input(assessments, **selection)


async def save_filings_only_memo(session, publications):
    """Save a completed filings-only memo citing one owned passage, then read it.

    The row is saved directly, so the job needs no saved financial
    unavailability, which a new filings-only run requires.
    """
    scope, _, _, sessions = publications
    inputs = memo_input(publications)
    passage = next(iter(inputs.allowed_passages.values()))
    configuration = initial_filings_only_configuration()
    output = memo(f"Saved summary. [[passage:{passage.passage_id}]]")
    session.add(
        ResearchMemoRun(
            id=uuid4(),
            research_job_id=scope["research_job_id"],
            assessment_set_id=scope["assessment_set_id"],
            input_digest=inputs.content_digest,
            input_snapshot=inputs.snapshot(),
            configuration_digest=configuration.content_digest,
            configuration_snapshot=configuration.model_dump(mode="json"),
            status="completed",
            completed_at=func.now(),
            output_snapshot=output.model_dump(mode="json"),
            cited_passages=[passage.model_dump(mode="json")],
        )
    )
    await session.flush()
    return await repository(session, sessions).get_for_research_job(
        scope["research_job_id"], scope["user_id"]
    )


@pytest.fixture
async def financial_run(publications):
    scope, _, financial, sessions = publications
    async with sessions() as session, session.begin():
        claimed = await repository(session, sessions).ensure_and_claim_run(
            **scope, configuration_factory=configuration
        )
    return scope, financial, sessions, claimed


def memo(text="Saved memo."):
    return ResearchMemoOutput(
        research_memo=text, assumptions=(), ranked_research_backlog=()
    )
