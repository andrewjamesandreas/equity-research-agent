"""Owned complete-set publication and citation reads; caller owns transactions."""

from collections.abc import Collection
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_jobs.question_assessment.contracts import (
    CitedPassage,
    CompleteAssessmentSet,
    QuestionAssessment,
)
from database.crud.claims import ResearchJobInactiveError
from database.research_jobs.models import ResearchJob, Status
from database.crud.question_assessment.question_assessments import (
    CompletedQuestionAssessment,
    PinnedAssessmentBatch,
    QuestionAssessmentRepository,
)
from database.question_assessment.models import QuestionAssessmentSet


def _assessment(completed: CompletedQuestionAssessment) -> QuestionAssessment:
    """Expose deterministic and cited completions through one assessment contract."""
    if isinstance(completed.result, QuestionAssessment):
        return completed.result
    return QuestionAssessment(
        assessment_id=completed.id,
        context=completed.execution.context,
        question=completed.execution.input.question,
        input_digest=completed.execution.input.content_digest,
        **completed.result.model_dump(),
    )


def _complete_set(
    row: QuestionAssessmentSet,
    complete: tuple[PinnedAssessmentBatch, tuple[CompletedQuestionAssessment, ...]]
    | None,
) -> CompleteAssessmentSet:
    """Check the durable publication manifest before detaching a complete set."""
    if complete is None:
        raise ValueError("Published assessment set is no longer complete")
    batch, completed = complete
    if row.batch_id != batch.id or row.assessment_ids != [
        str(item.id) for item in completed
    ]:
        raise ValueError("Published assessment set differs from its ordered batch")
    return CompleteAssessmentSet(
        id=row.id,
        context=batch.context,
        question_set_digest=batch.question_set.content_digest,
        configuration_digest=batch.configuration_digest,
        assessments=tuple(_assessment(item) for item in completed),
    )


class QuestionAssessmentSetRepository:
    """Narrow ResearchJob-scoped handoff independent of graph and synthesis code."""

    def __init__(
        self, session: AsyncSession, assessments: QuestionAssessmentRepository
    ) -> None:
        """Bind repositories to the same caller-owned session and transaction."""
        if assessments.session is not session:
            raise ValueError("Assessment set repositories must share a session")
        self.session = session
        self._assessments = assessments

    async def publish(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> CompleteAssessmentSet | None:
        """Publish readiness once all pinned questions have validated durable results.

        Semantic coverage never gates readiness. The caller must commit before
        handing off the returned set. Concurrent publishers serialize on the job.

        Returns:
            A complete set, or None while any question is missing or unfinished.

        Raises:
            PermissionError: The ResearchJob belongs to another user.
            ValueError: Incompatible/corrupt records or a new terminal publication.
        """
        job = await self.session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id, ResearchJob.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        complete = await self._assessments.get_complete_assessments(
            research_job_id, user_id, batch_id, supported_versions=supported_versions
        )
        existing = await self._publication(batch_id)
        if existing is not None:
            return _complete_set(existing, complete)
        if job.status not in Status.ACTIVE:
            raise ResearchJobInactiveError(
                "Terminal ResearchJobs cannot publish assessment sets"
            )
        if complete is None:
            return None
        batch, completed = complete
        row = QuestionAssessmentSet(
            id=uuid4(),
            batch_id=batch.id,
            assessment_ids=[str(item.id) for item in completed],
        )
        async with self.session.begin_nested():
            self.session.add(row)
            await self.session.flush()
        return _complete_set(row, complete)

    async def _publication(self, batch_id: UUID) -> QuestionAssessmentSet | None:
        """Load the manifest only after authorizing and validating its batch."""
        return await self.session.scalar(
            select(QuestionAssessmentSet)
            .where(QuestionAssessmentSet.batch_id == batch_id)
            .execution_options(populate_existing=True)
        )

    async def get_for_research_job(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> CompleteAssessmentSet | None:
        """Recover a published set using saved pins and validated retained sources.

        Terminal jobs support reads. No local configuration, model or search is
        loaded. None means readiness has not been published, even if work is done.
        Unknown/cross-job batches and corrupt published records raise ValueError.
        """
        complete = await self._assessments.get_complete_assessments(
            research_job_id, user_id, batch_id, supported_versions=supported_versions
        )
        row = await self._publication(batch_id)
        if row is None:
            return None
        return _complete_set(row, complete)

    async def get_cited_passage(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        passage_id: UUID,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> CitedPassage:
        """Resolve a citation only within this job's published assessment set.

        Returns:
            The exact excerpt, Unicode range and validated retained source metadata.

        Raises:
            PermissionError: The job belongs to another user.
            ValueError: No ready set, unknown/foreign citation or corrupt source.
        """
        ready = await self.get_for_research_job(
            research_job_id, user_id, batch_id, supported_versions=supported_versions
        )
        if ready is None:
            raise ValueError("ResearchJob has no published complete assessment set")
        for assessment in ready.assessments:
            for passage in assessment.passages:
                if passage.passage_id == passage_id:
                    return passage
        raise ValueError("Cited passage does not belong to this assessment set")
