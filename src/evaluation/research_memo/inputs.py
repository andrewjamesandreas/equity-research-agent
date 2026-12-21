"""Read an owned saved memo run and the SEC evidence its writer request cites."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment import citations
from app.services.research_jobs.research_memo import request
from app.services.research_jobs.research_memo.runs import SavedResearchMemoRun
from database.crud.question_assessment import question_assessments
from database.crud.research_memo import research_memos


@dataclass(frozen=True)
class EvaluationTarget:
    """The saved memo run an evaluation reads, and the owner it must belong to.

    Attributes:
        research_job_id: ResearchJob that selected the memo.
        user_id: Owner used for every repository read.
        run_id: Memo run pinned by the evaluation.
    """

    research_job_id: UUID
    user_id: UUID
    run_id: UUID


async def load_evaluation_inputs(
    target: EvaluationTarget, sessions: async_sessionmaker[AsyncSession]
) -> tuple[SavedResearchMemoRun, request.SecProjection]:
    """Read the owned run and detach its verified question audits.

    The session closes before this returns, so no model call holds it open.

    Args:
        target: The owned memo run to read.
        sessions: Factory for the read session and the repositories' own sessions.

    Returns:
        The saved run and its ordered, question-scoped SEC evidence.

    Raises:
        ValueError: The owned job lacks the expected memo run.
        PermissionError: The job belongs to a different user.
    """
    async with sessions() as session:
        memos = research_memos.ResearchMemoRepository.for_session(
            session,
            sessions,
            supported_versions=citations.SUPPORTED_ASSESSMENT_VERSIONS,
        )
        saved = await memos.get_for_research_job(target.research_job_id, target.user_id)
        if saved is None or saved.id != target.run_id:
            raise ValueError("The owned job does not contain the requested memo run")
        sec = await request.load_sec_projection(
            saved.inputs.assessment_input,
            question_assessments.QuestionAssessmentRepository(session, sessions),
        )
    return saved, sec
