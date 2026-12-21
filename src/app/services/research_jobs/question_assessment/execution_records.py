"""Durable Question Execution records, execution errors and their failure mappings."""

import asyncio
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.domain.contract_types import NonBlankText
from app.services.documents.sec_edgar import chunk_citation_spans
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.research_jobs.question_assessment.provider_capacity import (
    ProviderCapacityPolicy,
)


class QuestionExecutionStatus(StrEnum):
    """Execution lifecycle, independent of semantic assessment status."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AssessmentOrigin(StrEnum):
    """Application origin for deterministic and model-backed completions."""

    DETERMINISTIC_EMPTY_EVIDENCE = "deterministic_empty_evidence"
    MODEL = "model"


QuestionExecutionFailureType = Literal[
    "provider_failure",
    "timeout",
    "malformed_output",
    "budget_exhausted",
    "cancelled",
    "input_rejected",
    "configuration_error",
]

ARGUMENT_CAPTURE_BYTES = 64 * 1024
FEEDBACK_CAPTURE_BYTES = 8 * 1024


class StructuredResponseObservation(BaseModel):
    """Bounded visible output-tool arguments and their validation feedback."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str | None = Field(default=None, max_length=128)
    output_tool_call_count: int = Field(default=0, ge=0, strict=True)
    arguments: str | None = None
    arguments_truncated: bool = False
    issue_type: Literal["schema", "citation", "output_size"] | None = None
    issue_code: str | None = Field(default=None, max_length=128)
    feedback: str | None = None
    feedback_truncated: bool = False

    @model_validator(mode="after")
    def validate_capture_bounds(self) -> "StructuredResponseObservation":
        if (
            self.arguments is not None
            and len(self.arguments.encode("utf-8")) > ARGUMENT_CAPTURE_BYTES
        ):
            raise ValueError("Structured argument capture exceeds its byte limit")
        if (
            self.feedback is not None
            and len(self.feedback.encode("utf-8")) > FEEDBACK_CAPTURE_BYTES
        ):
            raise ValueError("Structured feedback capture exceeds its byte limit")
        if (self.issue_type is None) != (self.feedback is None):
            raise ValueError("Structured issue and feedback must be recorded together")
        if self.issue_code is not None and self.issue_type is None:
            raise ValueError("Structured issue code requires an issue type")
        return self


class QuestionModelAttempt(BaseModel):
    """One actual provider request, including failed attempts without transcripts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_id: UUID
    model_request_number: int = Field(gt=0, strict=True)
    request_number: int = Field(gt=0, strict=True)
    provider_retry_number: int = Field(ge=0, strict=True)
    outcome: Literal["response", "provider_error", "interrupted"]
    started_at: AwareDatetime
    completed_at: AwareDatetime
    provider_latency_ms: float = Field(ge=0, allow_inf_nan=False)
    provider_capacity_wait_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    usage: dict[str, JsonValue] | None = None
    batch_budget_overrun_reason: NonBlankText | None = None
    error_type: NonBlankText | None = None
    error_message: NonBlankText | None = None
    structured_response: StructuredResponseObservation | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> "QuestionModelAttempt":
        if self.completed_at < self.started_at:
            raise ValueError("Provider attempt completed before it started")
        failed = self.outcome != "response"
        if failed != (self.error_type is not None and self.error_message is not None):
            raise ValueError("Provider attempt error details do not match its outcome")
        if self.batch_budget_overrun_reason is not None and failed:
            raise ValueError(
                "Only a provider response can report a batch budget overrun"
            )
        if failed and self.structured_response is not None:
            raise ValueError("Only a provider response can contain structured output")
        return self


def count_provider_retries(attempts: Iterable[QuestionModelAttempt]) -> int:
    """Count provider attempts that retried an earlier request."""
    return sum(attempt.provider_retry_number > 0 for attempt in attempts)


def count_output_retries(attempts: Iterable[QuestionModelAttempt]) -> int:
    """Count provider responses after the first; each asked the model to try again."""
    return max(0, sum(attempt.outcome == "response" for attempt in attempts) - 1)


class QuestionExecutionFailure(BaseModel):
    """Actionable terminal diagnostics for one unsuccessful question execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure_type: QuestionExecutionFailureType
    error_type: NonBlankText
    message: NonBlankText
    started_at: AwareDatetime
    completed_at: AwareDatetime
    provider_retry_count: int = Field(ge=0, strict=True)
    output_retry_count: int = Field(ge=0, strict=True)
    provider_latency_ms: float = Field(ge=0, allow_inf_nan=False)
    model_usage: dict[str, JsonValue] | None = None
    attempts: tuple[QuestionModelAttempt, ...]
    provider_capacity_policy: ProviderCapacityPolicy | None = None
    provider_route: NonBlankText | None = None
    provider_capacity_wait_ms: float = Field(default=0, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_diagnostics(self) -> "QuestionExecutionFailure":
        if self.completed_at < self.started_at:
            raise ValueError("Failed execution completed before it started")
        if any(
            item.request_number != index
            for index, item in enumerate(self.attempts, start=1)
        ):
            raise ValueError("Provider attempt request identities are out of order")
        if self.provider_retry_count != count_provider_retries(self.attempts):
            raise ValueError("Provider retry count differs from recorded attempts")
        return self


class SuccessfulQuestionExecution(BaseModel):
    """The accepted proposal and all successful-run call evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    provider_capacity_policy: ProviderCapacityPolicy | None = None
    provider_route: NonBlankText | None = None
    provider_capacity_wait_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    proposal: ProposedSpanQuestionAssessment
    prepared_citation: dict[str, JsonValue]
    passage_ref_mapping: dict[str, tuple[str, ...]]
    model_messages: tuple[dict[str, JsonValue], ...] = Field(min_length=1)
    model_usage: dict[str, JsonValue] | None = None
    provider_attempts: tuple[QuestionModelAttempt, ...] = ()
    provider_retry_count: int = Field(default=0, ge=0, strict=True)
    output_retry_count: int = Field(default=0, ge=0, strict=True)
    provider_latency_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    started_at: AwareDatetime
    completed_at: AwareDatetime

    @property
    def batch_budget_overrun_reason(self) -> str | None:
        """Return a provider-reported batch overrun preserved in its attempt audit."""
        return next(
            (
                attempt.batch_budget_overrun_reason
                for attempt in reversed(self.provider_attempts)
                if attempt.batch_budget_overrun_reason is not None
            ),
            None,
        )

    @model_validator(mode="after")
    def validate_times_and_attempts(self) -> "SuccessfulQuestionExecution":
        if self.completed_at < self.started_at:
            raise ValueError("Completed execution precedes its start")
        if self.provider_retry_count != count_provider_retries(self.provider_attempts):
            raise ValueError("Provider retry count differs from recorded attempts")
        if self.output_retry_count != count_output_retries(self.provider_attempts):
            raise ValueError("Output retry count differs from recorded attempts")
        return self


class ModelCompletion(BaseModel):
    """A model execution that saved its accepted proposal and call audit.

    A saved execution keeps no provider capacity policy, provider route or
    capacity wait for a success, so one read back holds their defaults. Compare
    two completions by the columns they store, not by equality.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    call: SuccessfulQuestionExecution


class EmptyEvidenceCompletion(BaseModel):
    """A deterministic completion for a question with no evidence; no model ran."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    started_at: AwareDatetime
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def validate_times(self) -> "EmptyEvidenceCompletion":
        if self.completed_at < self.started_at:
            raise ValueError("Empty-evidence completion precedes its start")
        return self


class FailedExecution(BaseModel):
    """An execution that ended without a saved assessment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure: QuestionExecutionFailure


type ExecutionOutcome = ModelCompletion | EmptyEvidenceCompletion | FailedExecution
"""How a finished Question Execution ended; each shape fills its own columns."""


class QuestionExecutionError(RuntimeError):
    """A question could not produce a valid, durable assessment."""

    def __init__(self, failure: QuestionExecutionFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class QuestionExecutionCancelled(asyncio.CancelledError):
    """Cancellation with diagnostics available for durable interruption records."""

    def __init__(self, failure: QuestionExecutionFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class QuestionRequestBudgetExceeded(RuntimeError):
    """The combined provider and validation work reached the request ceiling."""


class QuestionBatchBudgetExceeded(QuestionRequestBudgetExceeded):
    """The shared pinned batch budget cannot reserve another provider request."""


class QuestionBatchBudgetOverrun(RuntimeError):
    """A validated response was saved after actual usage crossed its batch cap."""

    failure_type = "budget_exhausted"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class QuestionInputRejected(ValueError):
    """The complete initial request cannot fit its pinned input budget."""


class QuestionWorkClaimedError(RuntimeError):
    """Another worker owns an active claim; retry after its lease or completion."""


@dataclass(frozen=True)
class QuestionBatchRequestReservation:
    """Durable capacity reserved before one provider request is dispatched."""

    reservation_id: UUID
    max_output_tokens: int


@dataclass(frozen=True)
class QuestionExecutionAccounting:
    """Detached attempt evidence and its execution-owned metrics."""

    attempts: tuple[QuestionModelAttempt, ...] = ()
    provider_retry_count: int = 0
    output_retry_count: int = 0
    provider_latency_ms: float = 0
    provider_capacity_wait_ms: float = 0
    provider_route: str | None = None
    provider_capacity_policy: ProviderCapacityPolicy | None = None

    def failure(
        self,
        *,
        failure_type: QuestionExecutionFailureType,
        error_type: str,
        message: str,
        started_at: datetime,
        completed_at: datetime,
        model_usage: dict[str, JsonValue] | None,
    ) -> QuestionExecutionFailure:
        """Construct failure diagnostics with the owning path's usage projection."""
        return QuestionExecutionFailure(
            failure_type=failure_type,
            error_type=error_type,
            message=message,
            started_at=started_at,
            completed_at=completed_at,
            provider_retry_count=self.provider_retry_count,
            output_retry_count=self.output_retry_count,
            provider_latency_ms=self.provider_latency_ms,
            model_usage=deepcopy(model_usage),
            attempts=self.attempts,
            provider_capacity_policy=self.provider_capacity_policy,
            provider_route=self.provider_route,
            provider_capacity_wait_ms=self.provider_capacity_wait_ms,
        )

    def failed_model_usage(self) -> dict[str, JsonValue] | None:
        """Project only provider-reported token usage from failed attempts."""
        if not self.attempts:
            return None

        usage_totals: dict[str, int] = {}
        for attempt in self.attempts:
            for name in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
            ):
                value = (attempt.usage or {}).get(name)
                if isinstance(value, int):
                    usage_totals[name] = usage_totals.get(name, 0) + value
        return {"requests": len(self.attempts), **usage_totals}


def publication_execution_failure(
    *,
    audit: SuccessfulQuestionExecution | None,
    failure_type: QuestionExecutionFailureType,
    error_type: str,
    message: str,
    completed_at: datetime,
    fallback_started_at: datetime,
    provider_route: str | None,
) -> QuestionExecutionFailure:
    """Retain completed-call evidence when durable publication fails.

    Accepted audit metrics and usage are authoritative; without an audit no
    provider activity is inferred. The runner supplies classification, timing
    and the pinned route and retains ownership of persistence.

    Completion cannot precede the latest confirmed execution event when the
    database and worker clocks differ or the wall clock moves backwards.
    """
    accounting = QuestionExecutionAccounting(provider_route=provider_route)
    started_at = fallback_started_at
    latest_event = fallback_started_at
    if audit is not None:
        started_at = audit.started_at
        latest_event = audit.completed_at
        accounting = QuestionExecutionAccounting(
            attempts=tuple(
                attempt.model_copy(deep=True) for attempt in audit.provider_attempts
            ),
            provider_retry_count=audit.provider_retry_count,
            output_retry_count=audit.output_retry_count,
            provider_latency_ms=audit.provider_latency_ms or 0,
            provider_capacity_wait_ms=audit.provider_capacity_wait_ms,
            provider_route=provider_route,
            provider_capacity_policy=audit.provider_capacity_policy,
        )
    return accounting.failure(
        failure_type=failure_type,
        error_type=error_type,
        message=message,
        started_at=started_at,
        completed_at=max(completed_at, latest_event),
        model_usage=audit.model_usage if audit is not None else None,
    )


def publication_failure(
    exc: BaseException,
    *,
    audit: SuccessfulQuestionExecution | None,
    started_at: datetime,
    provider_route: str | None,
) -> QuestionExecutionFailure:
    """Return the diagnostics carried by ``exc``, or map it to a publication failure."""
    if isinstance(exc, (QuestionExecutionError, QuestionExecutionCancelled)):
        return exc.failure
    failure_type: Literal["cancelled", "input_rejected", "timeout", "provider_failure"]
    error_type = type(exc).__name__
    message = "Question worker failed before completing publication."
    if isinstance(exc, asyncio.CancelledError):
        failure_type = "cancelled"
        message = "Question execution was interrupted during result publication."
    elif isinstance(exc, chunk_citation_spans.SpanPreparationError):
        failure_type = "input_rejected"
        error_type = exc.code
        message = str(exc)
    elif isinstance(exc, TimeoutError):
        failure_type = "timeout"
    else:
        failure_type = "provider_failure"
    return publication_execution_failure(
        audit=audit,
        failure_type=failure_type,
        error_type=error_type,
        message=message,
        fallback_started_at=started_at,
        completed_at=datetime.now(timezone.utc),
        provider_route=provider_route,
    )


def batch_failure_details(cause: Exception) -> tuple[str | None, str | None]:
    """Return the batch error's failure type and reason, preferring recorded details."""
    failure = getattr(cause, "failure", None)
    return (
        getattr(failure, "failure_type", getattr(cause, "failure_type", None)),
        getattr(failure, "message", getattr(cause, "reason", None)),
    )
