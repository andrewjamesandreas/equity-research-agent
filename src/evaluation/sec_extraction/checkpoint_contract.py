"""The run checkpoint that measurement and review save through, and its failures."""

from abc import ABC, abstractmethod
from typing import Literal
from uuid import UUID

from pydantic_ai import models

from evaluation.sec_extraction.records import CaseMeasurement, ReviewExecution
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchRequestReservation,
    QuestionModelAttempt,
)

Phase = Literal["assessment", "review"]


class AssessmentEvaluationCheckpointError(RuntimeError):
    """A named durable checkpoint could not be committed or verified."""


def checkpoint_cause(
    error: BaseException,
) -> AssessmentEvaluationCheckpointError | None:
    """Find a storage failure wrapped by provider or agent exceptions."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, AssessmentEvaluationCheckpointError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


class InvocationBudget(ABC):
    """One invocation's request allowance and visible-response checkpoints."""

    @abstractmethod
    async def reserve_request(
        self, *, input_tokens: int, output_tokens: int
    ) -> QuestionBatchRequestReservation:
        """Commit the request's token allowance before provider dispatch."""

    @abstractmethod
    async def reconcile_request(
        self,
        reservation_id: UUID,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None:
        """Record known usage and return any budget overrun reason."""

    @abstractmethod
    async def observe(self, attempts: tuple[QuestionModelAttempt, ...]) -> None:
        """Commit visible responses and feedback before another request."""


class RunCheckpoint(ABC):
    """Save one run's cases, reviews and summary as each finishes."""

    @abstractmethod
    def budget_for(self, case_id: str, phase: Phase) -> InvocationBudget | None:
        """Return a fresh allowance owner for one case's assessment or review."""

    @abstractmethod
    async def save_case(self, measurement: CaseMeasurement) -> None:
        """Commit the measured output and its attempts before the next case."""

    @abstractmethod
    async def save_review_request(
        self, case_id: str, output_digest: str, request: dict
    ) -> None:
        """Commit the reviewer input bound to the case's saved output."""

    @abstractmethod
    async def save_review(
        self, execution: ReviewExecution, *, rubric_version: str
    ) -> None:
        """Commit a review verdict or failure against the saved output."""

    @abstractmethod
    async def save_summary(self, summary: dict, *, complete: bool) -> None:
        """Commit aggregate metrics after the case and review checkpoints."""


class OfflineRunCheckpoint(RunCheckpoint):
    """Save nothing, for runs that make no external model request.

    Tests that disable external model requests pass one to exercise the
    model-free and fake-model paths without a database.
    """

    def __init__(self) -> None:
        """Refuse to stand in for a durable checkpoint.

        Raises:
            ValueError: External model requests are enabled.
        """
        if models.ALLOW_MODEL_REQUESTS:
            raise ValueError(
                "Live evaluation requires a durable checkpoint before model calls"
            )

    def budget_for(self, case_id: str, phase: Phase) -> None:
        return None

    async def save_case(self, measurement: CaseMeasurement) -> None:
        return None

    async def save_review_request(
        self, case_id: str, output_digest: str, request: dict
    ) -> None:
        return None

    async def save_review(
        self, execution: ReviewExecution, *, rubric_version: str
    ) -> None:
        return None

    async def save_summary(self, summary: dict, *, complete: bool) -> None:
        return None
