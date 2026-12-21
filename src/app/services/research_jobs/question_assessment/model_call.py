"""Governed agent runs: request budgets, provider retries and failure classification."""

import asyncio
import json
import sys
from asyncio import sleep as async_sleep
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from time import perf_counter
from typing import Literal, Protocol
from uuid import UUID, uuid4

import httpx
from pydantic import JsonValue, TypeAdapter, ValidationError
from pydantic_ai import Agent, AgentRunResult, ModelRetry, RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    OutputContext,
    WrapModelRequestHandler,
    WrapOutputProcessHandler,
)
from pydantic_ai.exceptions import (
    AgentRunError,
    ModelAPIError,
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits

from app.agents import model_requests
from app.domain.contract_types import dotted_validation_errors
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.research_jobs.question_assessment.configuration import (
    QuestionExecutionLimits,
)
from app.services.research_jobs.question_assessment.provider_capacity import (
    ProviderCapacityReservation,
    ProviderCapacityUnavailable,
    RedisQuestionProviderCapacity,
)
from app.services.research_jobs.question_assessment.execution_records import (
    ARGUMENT_CAPTURE_BYTES,
    FEEDBACK_CAPTURE_BYTES,
    QuestionBatchBudgetExceeded,
    QuestionBatchRequestReservation,
    QuestionExecutionAccounting,
    QuestionExecutionFailure,
    QuestionExecutionFailureType,
    QuestionInputRejected,
    QuestionModelAttempt,
    QuestionRequestBudgetExceeded,
    StructuredResponseObservation,
    SuccessfulQuestionExecution,
    count_output_retries,
    count_provider_retries,
)


def _bounded_utf8(value: str, limit: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8")
    if len(encoded) <= limit:
        return value, False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


QuestionObservationSink = Callable[[tuple[QuestionModelAttempt, ...]], Awaitable[None]]


class QuestionBatchBudget(Protocol):
    """Reserve and reconcile requests against one pinned batch's durable budget."""

    async def reserve_request(
        self, *, input_tokens: int, output_tokens: int
    ) -> QuestionBatchRequestReservation: ...

    async def reconcile_request(
        self,
        reservation_id: UUID,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None: ...


def _safe_provider_error(error: Exception) -> tuple[str, str]:
    if isinstance(error, ModelHTTPError):
        return "ModelHTTPError", f"Model provider returned HTTP {error.status_code}."
    if isinstance(error, ModelAPIError):
        return "ModelAPIError", "Model provider request failed after connection setup."
    return type(error).__name__, "Model provider request failed."


def reported_tokens(count: int) -> int | None:
    """Return a provider token count, treating zero as not reported."""
    return count if count > 0 else None


@dataclass(frozen=True)
class _DispatchSlot:
    """One provider attempt holding its capacity permit and batch reservation."""

    permit: ProviderCapacityReservation
    reservation: QuestionBatchRequestReservation | None
    attempt_id: UUID
    input_tokens: int
    """The estimated input tokens charged before dispatch."""
    max_tokens: int
    """The output allowance after the question and batch budget caps."""
    started_at: datetime
    started: float
    """The ``perf_counter`` reading when the attempt was dispatched."""


class QuestionExecutionBudget(AbstractCapability[object]):
    """Count real provider requests and retry transient failures with bounded delay."""

    def __init__(
        self,
        limits: QuestionExecutionLimits,
        provider_capacity: RedisQuestionProviderCapacity,
        *,
        batch_budget: QuestionBatchBudget | None = None,
        provider_route: str | None = None,
        observation_sink: QuestionObservationSink | None = None,
    ) -> None:
        super().__init__()
        self.limits = limits
        self._batch_budget = batch_budget
        self._provider_capacity = provider_capacity
        self.provider_route = provider_route
        self._observation_sink = observation_sink
        self._observation_dirty = False
        self._capacity_wait_ms = 0.0
        self._capacity_wait_started: float | None = None
        self.attempts: list[QuestionModelAttempt] = []
        self._model_request_number = 0
        self._provider_retry_number = 0
        self._input_tokens_spent = 0
        self._output_tokens_spent = 0
        self._retry_delay = limits.retry_backoff_seconds

    def _observe_response(
        self, response: ModelResponse, request_context: ModelRequestContext
    ) -> StructuredResponseObservation:
        output_names = {
            tool.name for tool in request_context.model_request_parameters.output_tools
        }
        tool_calls = [
            part
            for part in response.parts
            if isinstance(part, ToolCallPart) and part.tool_name in output_names
        ]
        if not tool_calls:
            return StructuredResponseObservation()
        if len(tool_calls) == 1:
            raw_arguments = tool_calls[0].args_as_json_str()
        else:
            raw_arguments = json.dumps(
                [
                    {"tool_name": part.tool_name, "arguments": part.args_as_json_str()}
                    for part in tool_calls
                ],
                ensure_ascii=False,
            )
        arguments, truncated = _bounded_utf8(raw_arguments, ARGUMENT_CAPTURE_BYTES)
        return StructuredResponseObservation(
            tool_name=tool_calls[0].tool_name if len(tool_calls) == 1 else None,
            output_tool_call_count=len(tool_calls),
            arguments=arguments,
            arguments_truncated=truncated,
        )

    def record_output_issue(
        self,
        issue_type: Literal["schema", "citation", "output_size"],
        feedback: str,
        *,
        issue_code: str | None = None,
    ) -> None:
        """Attach a rejection to the response that caused it, even after retries."""
        if not self.attempts or self.attempts[-1].outcome != "response":
            return
        observation = self.attempts[-1].structured_response
        if observation is None:
            return
        bounded_feedback, truncated = _bounded_utf8(feedback, FEEDBACK_CAPTURE_BYTES)
        self.attempts[-1] = self.attempts[-1].model_copy(
            update={
                "structured_response": observation.model_copy(
                    update={
                        "issue_type": issue_type,
                        "issue_code": issue_code,
                        "feedback": bounded_feedback,
                        "feedback_truncated": truncated,
                    }
                )
            }
        )
        self._observation_dirty = True

    async def checkpoint_observations(self) -> None:
        """Pass a detached audit to an optional durable evaluation adapter."""
        if not self._observation_dirty or self._observation_sink is None:
            return
        snapshot = tuple(attempt.model_copy(deep=True) for attempt in self.attempts)
        await self._observation_sink(snapshot)
        self._observation_dirty = False

    async def on_output_validate_error(
        self,
        ctx: RunContext[object],
        *,
        output_context: object,
        output: object,
        error: ValidationError | ModelRetry,
    ) -> object:
        """Record schema parsing errors without changing Pydantic AI's retry."""
        if isinstance(error, ValidationError):
            issues = error.errors(
                include_input=False, include_url=False, include_context=False
            )
            feedback = "; ".join(f"{item['loc']}: {item['msg']}" for item in issues)
            issue_code = str(issues[0]["type"]) if issues else None
        else:
            feedback = error.message
            issue_code = type(error).__name__
        self.record_output_issue("schema", feedback, issue_code=issue_code)
        await self.checkpoint_observations()
        raise error

    async def wrap_output_process(
        self,
        ctx: RunContext[object],
        *,
        output_context: OutputContext,
        output: object,
        handler: WrapOutputProcessHandler,
    ) -> object:
        """Checkpoint citation rejection before control returns to the retry loop."""
        try:
            return await handler(output)
        except ModelRetry:
            await self.checkpoint_observations()
            raise

    @property
    def provider_capacity_wait_ms(self) -> float:
        waiting = (
            (perf_counter() - self._capacity_wait_started) * 1000
            if self._capacity_wait_started is not None
            else 0
        )
        return self._capacity_wait_ms + waiting

    @property
    def provider_retry_count(self) -> int:
        return count_provider_retries(self.attempts)

    @property
    def output_retry_count(self) -> int:
        """Count additional provider responses, excluding attempts never dispatched."""
        return count_output_retries(self.attempts)

    def _accounting_snapshot(self) -> QuestionExecutionAccounting:
        """Detach current attempts and derive their shared audit metrics."""
        attempts = tuple(attempt.model_copy(deep=True) for attempt in self.attempts)
        return QuestionExecutionAccounting(
            attempts=attempts,
            provider_retry_count=count_provider_retries(attempts),
            output_retry_count=self.output_retry_count,
            provider_latency_ms=sum(
                attempt.provider_latency_ms for attempt in attempts
            ),
            provider_capacity_wait_ms=self.provider_capacity_wait_ms,
            provider_route=self.provider_route,
            provider_capacity_policy=self._provider_capacity.policy,
        )

    def failed_execution(
        self,
        *,
        failure_type: QuestionExecutionFailureType,
        error_type: str,
        message: str,
        started_at: datetime,
        completed_at: datetime,
    ) -> QuestionExecutionFailure:
        """Build detached failure diagnostics from classified agent evidence."""
        accounting = self._accounting_snapshot()
        return accounting.failure(
            failure_type=failure_type,
            error_type=error_type,
            message=message,
            started_at=started_at,
            completed_at=completed_at,
            model_usage=accounting.failed_model_usage(),
        )

    def successful_execution(
        self,
        *,
        configuration_digest: str,
        proposal: ProposedSpanQuestionAssessment,
        prepared_citation: dict[str, JsonValue],
        passage_ref_mapping: dict[str, tuple[str, ...]],
        model_messages: Sequence[dict[str, JsonValue]],
        run_usage: RunUsage,
        started_at: datetime,
        completed_at: datetime,
    ) -> SuccessfulQuestionExecution:
        """Build a detached successful audit from accepted agent-owned evidence."""
        accounting = self._accounting_snapshot()
        model_usage = observed_model_usage(run_usage, accounting.attempts)
        return SuccessfulQuestionExecution(
            configuration_digest=configuration_digest,
            provider_capacity_policy=accounting.provider_capacity_policy,
            provider_route=accounting.provider_route,
            provider_capacity_wait_ms=accounting.provider_capacity_wait_ms,
            proposal=proposal.model_copy(deep=True),
            prepared_citation=deepcopy(prepared_citation),
            passage_ref_mapping=deepcopy(passage_ref_mapping),
            model_messages=deepcopy(tuple(model_messages)),
            model_usage=model_usage,
            provider_attempts=accounting.attempts,
            provider_retry_count=accounting.provider_retry_count,
            output_retry_count=accounting.output_retry_count,
            provider_latency_ms=accounting.provider_latency_ms,
            started_at=started_at,
            completed_at=completed_at,
        )

    def _request_input_size(
        self, request_context: ModelRequestContext
    ) -> tuple[int, int]:
        """Measure the complete request's input bytes and approximate tokens."""
        # Include schemas, instructions, history and framing; never shorten evidence.
        payload = model_requests.request_text(request_context)
        return len(payload.encode("utf-8")), model_requests.token_count(
            payload, self.limits.input_tokenizer
        )

    def _require_input_within_budget(self, input_bytes: int, input_tokens: int) -> None:
        """Reject a request above the pinned byte limit or remaining token budget.

        Raises:
            QuestionInputRejected: The first request exceeds a limit.
            QuestionRequestBudgetExceeded: A later request exceeds a limit.
        """
        error_type = (
            QuestionRequestBudgetExceeded if self.attempts else QuestionInputRejected
        )
        if input_bytes > self.limits.max_input_bytes:
            raise error_type(
                f"Complete question request is {input_bytes} bytes, above the pinned "
                f"{self.limits.max_input_bytes}-byte limit; evidence was not truncated."
            )
        if self._input_tokens_spent + input_tokens > self.limits.max_input_tokens:
            raise error_type(
                f"Complete question request requires approximately {input_tokens} input "
                f"tokens with {self.limits.input_tokenizer}; prior work used or reserved "
                f"{self._input_tokens_spent} of the pinned {self.limits.max_input_tokens} "
                "tokens. Raise the budget or reduce the pinned selection; evidence "
                "was not truncated."
            )

    async def wrap_model_request(
        self,
        ctx: RunContext[object],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        await self.checkpoint_observations()
        self._model_request_number += 1
        self._provider_retry_number = 0
        while True:
            input_tokens, max_tokens = self._admit_request(request_context)
            async with self._reserved_dispatch(
                input_tokens, max_tokens, request_context
            ) as slot:
                try:
                    response = await handler(request_context)
                except asyncio.CancelledError:
                    self._record_interrupted(slot)
                    raise
                except Exception as error:
                    await self._record_provider_error(slot, error)
                    await self._backoff_or_raise(error)
                    continue
                await self._record_response_and_enforce_budgets(
                    slot, response, request_context
                )
                return response

    def _admit_request(self, request_context: ModelRequestContext) -> tuple[int, int]:
        """Check the request, input-token and output-token limits before dispatch.

        Returns the request's input tokens and its output allowance, capped by
        the remaining question output budget.
        """
        if len(self.attempts) >= self.limits.max_requests:
            raise QuestionRequestBudgetExceeded(
                "Question execution reached its total provider-request limit"
            )
        input_bytes, input_tokens = self._request_input_size(request_context)
        self._require_input_within_budget(input_bytes, input_tokens)
        remaining_output = self.limits.max_output_tokens - self._output_tokens_spent
        if remaining_output <= 0:
            raise QuestionRequestBudgetExceeded(
                "Question execution exhausted its output-token allowance"
            )
        requested = (request_context.model_settings or {}).get(
            "max_tokens", remaining_output
        )
        return input_tokens, min(requested, remaining_output)

    @asynccontextmanager
    async def _reserved_dispatch(
        self,
        input_tokens: int,
        max_tokens: int,
        request_context: ModelRequestContext,
    ) -> AsyncIterator[_DispatchSlot]:
        """Hold provider capacity and any batch reservation for one attempt.

        Capacity wait accrues in two parts: the initial reservation wait, then
        the additional dispatch wait. The batch reservation caps ``max_tokens``.
        """
        self._capacity_wait_started = perf_counter()
        async with self._provider_capacity.reserve(
            input_tokens=input_tokens, output_tokens=max_tokens
        ) as permit:
            initial_wait_ms = permit.wait_ms
            self._capacity_wait_ms += initial_wait_ms
            self._capacity_wait_started = None
            reservation = await self._reserve_batch_budget(input_tokens, max_tokens)
            if reservation is not None:
                max_tokens = min(max_tokens, reservation.max_output_tokens)
            model_settings: ModelSettings = (
                request_context.model_settings.copy()
                if request_context.model_settings is not None
                else {}
            )
            model_settings["max_tokens"] = max_tokens
            request_context.model_settings = model_settings
            self._capacity_wait_started = perf_counter()
            try:
                async with permit.dispatch(
                    input_tokens=input_tokens, output_tokens=max_tokens
                ):
                    self._capacity_wait_ms += permit.wait_ms - initial_wait_ms
                    self._capacity_wait_started = None
                    self._input_tokens_spent += input_tokens
                    yield _DispatchSlot(
                        permit=permit,
                        reservation=reservation,
                        attempt_id=reservation.reservation_id
                        if reservation
                        else uuid4(),
                        input_tokens=input_tokens,
                        max_tokens=max_tokens,
                        started_at=datetime.now(timezone.utc),
                        started=perf_counter(),
                    )
            finally:
                if self._capacity_wait_started is not None:
                    self._capacity_wait_ms += permit.wait_ms - initial_wait_ms
                    self._capacity_wait_started = None

    async def _reserve_batch_budget(
        self, input_tokens: int, max_tokens: int
    ) -> QuestionBatchRequestReservation | None:
        """Reserve the request against the pinned batch budget, when one applies."""
        if self._batch_budget is None:
            return None
        reservation = await self._batch_budget.reserve_request(
            input_tokens=input_tokens, output_tokens=max_tokens
        )
        if reservation.max_output_tokens < 1:
            raise QuestionBatchBudgetExceeded(
                "Pinned assessment batch output-token budget is exhausted."
            )
        return reservation

    def _append_attempt(
        self,
        slot: _DispatchSlot,
        outcome: Literal["response", "provider_error", "interrupted"],
        *,
        usage: dict[str, JsonValue] | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        structured_response: StructuredResponseObservation | None = None,
    ) -> None:
        """Record one completed provider attempt for the durable audit."""
        self.attempts.append(
            QuestionModelAttempt(
                attempt_id=slot.attempt_id,
                provider_capacity_wait_ms=slot.permit.wait_ms,
                model_request_number=self._model_request_number,
                request_number=len(self.attempts) + 1,
                provider_retry_number=self._provider_retry_number,
                outcome=outcome,
                started_at=slot.started_at,
                completed_at=datetime.now(timezone.utc),
                provider_latency_ms=(perf_counter() - slot.started) * 1000,
                usage=usage,
                error_type=error_type,
                error_message=error_message,
                structured_response=structured_response,
            )
        )
        self._observation_dirty = True

    def _record_interrupted(self, slot: _DispatchSlot) -> None:
        self._append_attempt(
            slot,
            "interrupted",
            error_type="CancelledError",
            error_message="Provider request was interrupted.",
        )

    async def _record_provider_error(
        self, slot: _DispatchSlot, error: Exception
    ) -> None:
        if isinstance(
            error, (ModelAPIError, httpx.TimeoutException)
        ) and not isinstance(error, ModelHTTPError):
            # No response tells us how much an ambiguous upstream request
            # generated. Reserve its full allowance without claiming usage.
            self._output_tokens_spent += slot.max_tokens
        error_type, error_message = _safe_provider_error(error)
        self._append_attempt(
            slot, "provider_error", error_type=error_type, error_message=error_message
        )
        await self.checkpoint_observations()

    async def _backoff_or_raise(self, error: Exception) -> None:
        """Wait before retrying a transient provider error, or re-raise it."""
        if (
            not is_retryable_provider_error(error)
            or self.provider_retry_count >= self.limits.provider_retries
        ):
            raise error
        if len(self.attempts) >= self.limits.max_requests:
            raise QuestionRequestBudgetExceeded(
                "Provider retry would exceed the total question request limit"
            ) from error
        await async_sleep(self._retry_delay)
        self._retry_delay = min(
            self._retry_delay * 2, self.limits.max_retry_backoff_seconds
        )
        self._provider_retry_number += 1

    async def _record_response_and_enforce_budgets(
        self,
        slot: _DispatchSlot,
        response: ModelResponse,
        request_context: ModelRequestContext,
    ) -> None:
        """Account the response's usage, then enforce the question budgets.

        Raises:
            QuestionRequestBudgetExceeded: Reported usage exceeds the question's
                remaining token budget.
            ModelRetry: The response exceeds the pinned output byte limit.
        """
        reported_input = reported_tokens(response.usage.input_tokens)
        reported_output = reported_tokens(response.usage.output_tokens)
        accounted_input = (
            reported_input if reported_input is not None else slot.input_tokens
        )
        accounted_output = (
            reported_output if reported_output is not None else slot.max_tokens
        )
        slot.permit.record_usage(tokens=accounted_input + accounted_output)
        self._input_tokens_spent += accounted_input - slot.input_tokens
        self._output_tokens_spent += accounted_output
        self._append_attempt(
            slot,
            "response",
            usage=(
                TypeAdapter(RequestUsage).dump_python(response.usage, mode="json")
                if response.usage.has_values()
                else None
            ),
            structured_response=self._observe_response(response, request_context),
        )
        if slot.reservation is not None:
            await self._reconcile_batch_budget(
                slot.reservation, reported_input, reported_output
            )
        await self.checkpoint_observations()
        if (
            self._input_tokens_spent > self.limits.max_input_tokens
            or self._output_tokens_spent > self.limits.max_output_tokens
        ):
            raise QuestionRequestBudgetExceeded(
                "Provider-reported token usage exceeded the remaining question budget"
            )
        await self._check_output_size(response)

    async def _reconcile_batch_budget(
        self,
        reservation: QuestionBatchRequestReservation,
        reported_input: int | None,
        reported_output: int | None,
    ) -> None:
        """Settle the reservation and mark the last attempt with any overrun."""
        if self._batch_budget is None:
            return
        overrun_reason = await self._batch_budget.reconcile_request(
            reservation.reservation_id,
            input_tokens=reported_input,
            output_tokens=reported_output,
        )
        if overrun_reason is not None:
            self.attempts[-1] = self.attempts[-1].model_copy(
                update={"batch_budget_overrun_reason": overrun_reason}
            )

    async def _check_output_size(self, response: ModelResponse) -> None:
        """Ask the model for a shorter response when it exceeds the byte limit."""
        output_bytes = model_requests.response_output_bytes(response)
        if output_bytes <= self.limits.max_output_bytes:
            return
        self.record_output_issue(
            "output_size",
            f"Response exceeds the {self.limits.max_output_bytes}-byte output limit.",
            issue_code="output_size",
        )
        await self.checkpoint_observations()
        raise ModelRetry(
            f"Your response is {output_bytes} bytes, above the pinned "
            f"{self.limits.max_output_bytes}-byte output limit. Return a "
            "shorter full assessment with all required citations."
        )


def observed_model_usage(
    run_usage: RunUsage, attempts: Sequence[QuestionModelAttempt]
) -> dict[str, JsonValue]:
    """Project framework usage onto the provider attempts actually observed.

    Non-token metrics are kept; ``requests`` counts the attempts, and a token
    field is kept only when some attempt's provider reported it.
    """
    model_usage = deepcopy(TypeAdapter(RunUsage).dump_python(run_usage, mode="json"))
    model_usage["requests"] = len(attempts)
    for name in tuple(model_usage):
        if "tokens" in name and not any(
            (attempt.usage or {}).get(name) for attempt in attempts
        ):
            model_usage.pop(name)
    return model_usage


async def run_governed[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    prompt: str,
    *,
    deps: DepsT,
    model: OpenAIResponsesModel | OpenAIChatModel,
    budget: QuestionExecutionBudget,
    usage: RunUsage,
    owner: str,
) -> AgentRunResult[OutputT]:
    """Run ``agent`` once under the budget's pinned limits, then close the provider."""
    limits = budget.limits
    try:
        return await agent.run(
            prompt,
            model=model,
            model_settings=model.settings,
            deps=deps,
            message_history=[],
            usage=usage,
            usage_limits=UsageLimits(
                request_limit=limits.max_requests,
                input_tokens_limit=limits.max_input_tokens,
                output_tokens_limit=limits.max_output_tokens,
            ),
            retries={"output": limits.output_retries},
            capabilities=[budget],
        )
    finally:
        await model_requests.close_provider_preserving_primary_error(
            model.provider, primary_error=sys.exception(), owner=owner
        )


def is_retryable_provider_error(error: Exception) -> bool:
    """Retry only transient provider failures, never schema or policy errors."""
    if isinstance(error, ModelHTTPError):
        return error.status_code in {408, 409, 429} or error.status_code >= 500
    if isinstance(error, ModelAPIError):
        return True
    return isinstance(
        error,
        (httpx.TimeoutException, httpx.NetworkError, ConnectionError, TimeoutError),
    )


def classify_execution_error(
    error: Exception, *, owner: str
) -> tuple[
    Literal[
        "provider_failure",
        "malformed_output",
        "budget_exhausted",
        "input_rejected",
        "configuration_error",
    ],
    str,
    str,
]:
    """Return the failure type, error type and message for a failed model call."""
    if isinstance(error, (QuestionRequestBudgetExceeded, UsageLimitExceeded)):
        return "budget_exhausted", type(error).__name__, str(error)
    if isinstance(error, QuestionInputRejected):
        return "input_rejected", type(error).__name__, str(error)
    if isinstance(error, ProviderCapacityUnavailable):
        return "provider_failure", type(error).__name__, str(error)
    if isinstance(error, UnexpectedModelBehavior):
        return (
            "malformed_output",
            type(error).__name__,
            "Model output did not pass the pinned schema or citation checks "
            "within the configured output retry limit." + _validation_feedback(error),
        )
    if isinstance(error, (ModelAPIError, httpx.TimeoutException, httpx.NetworkError)):
        return (
            "provider_failure",
            type(error).__name__,
            "Model provider failed after the configured retry allowance.",
        )
    if isinstance(error, ValueError):
        return "configuration_error", type(error).__name__, str(error)
    if isinstance(error, AgentRunError):
        return "malformed_output", type(error).__name__, str(error)
    if is_retryable_provider_error(error):
        return (
            "provider_failure",
            type(error).__name__,
            "Model provider failed after the configured retry allowance.",
        )
    return "provider_failure", type(error).__name__, f"{owner} model execution failed."


def _validation_feedback(error: UnexpectedModelBehavior) -> str:
    """Describe the last retry or schema feedback that caused ``error``, if any."""
    cause = error.__cause__
    while cause is not None:
        if isinstance(cause, ModelRetry):
            return f" Last validation feedback: {cause.message}"
        if isinstance(cause, ValidationError):
            return f" Last validation feedback: {dotted_validation_errors(cause)}"
        cause = cause.__cause__
    return ""
