"""Owner-scoped reads of the SEC questions and passages used by a successful memo."""

from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import ColumnElement, String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.research_jobs.models import ResearchJob, Status
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentSet,
    QuestionCitedPassage,
)
from database.research_memo.models import ResearchMemoRun


def _published_memo(job_id: UUID, owner_id: UUID) -> tuple[ColumnElement[bool], ...]:
    return (
        ResearchJob.id == job_id,
        ResearchJob.user_id == owner_id,
        ResearchJob.status == Status.COMPLETED,
        ResearchMemoRun.status == "completed",
    )


async def read_questions(
    session: AsyncSession, job_id: UUID, owner_id: UUID
) -> JsonValue | None:
    """Read the ordered summary snapshots frozen at memo publication, without chunks."""
    snapshot = ResearchMemoRun.input_snapshot
    # Financial memos nest the original SEC-only input under assessment_input.
    summaries = func.coalesce(
        snapshot["assessment_input"]["assessments"], snapshot["assessments"]
    )
    return await session.scalar(
        select(summaries)
        .select_from(ResearchMemoRun)
        .join(ResearchJob, ResearchJob.id == ResearchMemoRun.research_job_id)
        .where(*_published_memo(job_id, owner_id))
    )


async def read_question_passage(
    session: AsyncSession, job_id: UUID, owner_id: UUID, passage_id: UUID
) -> JsonValue | None:
    """Read one immutable passage snapshot within the memo's published batch."""
    return await session.scalar(
        select(QuestionCitedPassage.snapshot)
        .select_from(ResearchMemoRun)
        .join(ResearchJob, ResearchJob.id == ResearchMemoRun.research_job_id)
        .join(
            QuestionAssessmentSet,
            QuestionAssessmentSet.id == ResearchMemoRun.assessment_set_id,
        )
        .join(
            QuestionAssessment,
            QuestionAssessment.batch_id == QuestionAssessmentSet.batch_id,
        )
        .join(
            QuestionCitedPassage,
            QuestionCitedPassage.assessment_id == QuestionAssessment.id,
        )
        .where(
            *_published_memo(job_id, owner_id),
            QuestionCitedPassage.id == passage_id,
            QuestionAssessmentSet.assessment_ids.contains(
                func.jsonb_build_array(cast(QuestionAssessment.id, String))
            ),
        )
    )
