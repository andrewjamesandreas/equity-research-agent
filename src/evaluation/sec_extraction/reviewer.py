"""One evaluation-only review agent run through the shared governed call."""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from time import perf_counter
from typing import Protocol

from pydantic import JsonValue
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.usage import RunUsage

from evaluation.sec_extraction.records import (
    CaseMeasurement,
    CaseReview,
    ReviewExecution,
)
from evaluation.sec_extraction.checkpoint_contract import (
    InvocationBudget,
    checkpoint_cause,
)
from evaluation.sec_extraction.review_contract import (
    FindingReviewProposal,
    ReviewDeps,
    review_contract,
)
from evaluation.sec_extraction.review_verdicts import FindingAndAnswerReview
from app.services.research_jobs.question_assessment import agent as question_agent
from app.services.research_jobs.question_assessment import (
    execution_records,
    model_call,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
)


class ReviewExecutionCancelled(asyncio.CancelledError):
    """Cancellation carrying the review diagnostics for the local report."""

    def __init__(self, execution: ReviewExecution) -> None:
        self.execution = execution
        super().__init__("Review interrupted")


def render_review_prompt(
    measurement: CaseMeasurement, configuration: ModelConfiguration
) -> str:
    """Render the exact prompt the reviewer's grader receives."""
    grader = review_contract(configuration).require_grader()
    assessment = measurement.assessment
    if assessment is None:
        raise ValueError("Failed assessments must skip model review")
    packet = grader.render_packet(measurement.case, assessment)
    return configuration.prompt + "\n" + json.dumps(packet, ensure_ascii=False)


def review_request_snapshot(
    measurement: CaseMeasurement, configuration: ModelConfiguration
) -> dict:
    """Freeze the reviewer-visible request before dispatch."""
    return {
        "prompt": render_review_prompt(measurement, configuration),
        "instructions": configuration.instructions,
        "output_schema": _output_schema(configuration),
        "output_digest": measurement.output_digest,
        "configuration_digest": configuration.content_digest,
    }


def validate_review_input_bytes(
    measurement: CaseMeasurement, configuration: ModelConfiguration
) -> None:
    """Reject an oversized review request before provider admission.

    Raises:
        QuestionInputRejected: The rendered request exceeds the input byte limit.
    """
    question_agent.require_input_within_limit(
        render_review_prompt(measurement, configuration),
        _output_schema(configuration),
        configuration,
        owner="Review",
    )


async def run_review_agent(
    measurement: CaseMeasurement,
    configuration: ModelConfiguration,
    *,
    invocation_budget: InvocationBudget | None = None,
) -> ReviewExecution:
    """Review one successful saved measurement; retain terminal call diagnostics.

    Raises:
        ReviewExecutionCancelled: The review was cancelled; it carries the
            diagnostics recorded so far.
        AssessmentEvaluationCheckpointError: A durable checkpoint failed.
    """
    measurement = question_agent.detached_copy(measurement)
    configuration = question_agent.detached_copy(configuration)
    assessment = measurement.assessment
    if assessment is None:
        raise ValueError("Failed assessments must skip model review")
    grader = review_contract(configuration).require_grader()
    prompt = render_review_prompt(measurement, configuration)
    started_at = datetime.now(timezone.utc)
    started = perf_counter()
    usage = RunUsage()
    cancelled = None
    with capture_run_messages() as messages:
        try:
            call = await question_agent.run_bounded_call(
                grader.agent,
                prompt,
                output_schema=grader.output_schema(),
                deps=lambda _budget: ReviewDeps(
                    measurement.case, assessment, configuration
                ),
                configuration=configuration,
                usage=usage,
                owner="Review",
                batch_budget=invocation_budget,
                observation_sink=(
                    invocation_budget.observe if invocation_budget else None
                ),
            )
            outcome = _ReviewOutcome(
                verdict=_case_review(measurement, call.result.output),
                failure=None,
                accounting=call.budget,
            )
        except execution_records.QuestionExecutionCancelled as error:
            cancelled = error
            outcome = _ReviewOutcome(None, error.failure, error.failure)
        except execution_records.QuestionExecutionError as error:
            _raise_checkpoint_failure(error)
            outcome = _ReviewOutcome(None, error.failure, error.failure)
    execution = _review_execution(
        measurement, outcome, messages, usage, started_at=started_at, started=started
    )
    if cancelled is not None:
        raise ReviewExecutionCancelled(execution) from cancelled
    return execution


class _CallAccounting(Protocol):
    @property
    def attempts(self) -> Sequence[execution_records.QuestionModelAttempt]: ...

    @property
    def provider_retry_count(self) -> int: ...

    @property
    def output_retry_count(self) -> int: ...

    @property
    def provider_capacity_wait_ms(self) -> float: ...


@dataclass(frozen=True)
class _ReviewOutcome:
    verdict: CaseReview | None
    failure: execution_records.QuestionExecutionFailure | None
    accounting: _CallAccounting


def _output_schema(configuration: ModelConfiguration) -> dict[str, JsonValue]:
    return review_contract(configuration).require_grader().output_schema()


def _case_review(
    measurement: CaseMeasurement, proposal: FindingReviewProposal
) -> CaseReview:
    return CaseReview(
        case_id=measurement.case.case_id,
        output_digest=measurement.output_digest,
        claims=(),
        qualifiers_preserved={item.key: item.satisfied for item in proposal.qualifiers},
        gaps_identified={item.key: item.satisfied for item in proposal.gaps},
        notes=proposal.notes,
        finding_and_answer=FindingAndAnswerReview(
            findings=proposal.findings, answer=proposal.answer
        ),
    )


def _raise_checkpoint_failure(error: BaseException) -> None:
    """Re-raise a durable checkpoint failure that the call classified as a failure."""
    checkpoint_error = checkpoint_cause(error)
    if checkpoint_error is not None:
        raise checkpoint_error from error


def _review_execution(
    measurement: CaseMeasurement,
    outcome: _ReviewOutcome,
    messages: list[ModelMessage],
    usage: RunUsage,
    *,
    started_at: datetime,
    started: float,
) -> ReviewExecution:
    accounting = outcome.accounting
    attempts = tuple(accounting.attempts)
    return ReviewExecution(
        case_id=measurement.case.case_id,
        output_digest=measurement.output_digest,
        verdict=outcome.verdict,
        failure=outcome.failure,
        attempts=attempts,
        model_messages=tuple(
            ModelMessagesTypeAdapter.dump_python(messages, mode="json")
        ),
        model_usage=model_call.observed_model_usage(usage, attempts),
        reported_models=tuple(
            sorted(
                {
                    message.model_name
                    for message in messages
                    if message.kind == "response" and message.model_name
                }
            )
        ),
        started_at=started_at,
        completed_at=datetime.now(timezone.utc),
        elapsed_ms=(perf_counter() - started) * 1000,
        provider_retry_count=accounting.provider_retry_count,
        output_retry_count=accounting.output_retry_count,
        provider_capacity_wait_ms=accounting.provider_capacity_wait_ms,
    )
