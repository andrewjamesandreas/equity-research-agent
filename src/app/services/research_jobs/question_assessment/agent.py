"""The shared question agent and the governed call shell every model call runs through."""

import asyncio
import json
import logging
from asyncio import create_task, wait
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from typing import Any, cast, get_type_hints

from redis.asyncio import Redis
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter
from pydantic_ai import Agent, AgentRunResult, ModelRetry, RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    OutputContext,
    WrapOutputValidateHandler,
)
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.settings import ModelSettings
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIChatModelSettings,
    OpenAIResponsesModel,
    OpenAIResponsesModelSettings,
)
from pydantic_ai.usage import RunUsage

from app.agents import model_requests
from app.services import async_cleanup
from app.services.research_jobs.question_assessment.citations import (
    AnswerForm,
    CitationValidationError,
    answer_form,
    local_passage_mapping,
    resolve_question_assessment,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.provider_capacity import (
    RedisQuestionProviderCapacity,
    configured_provider_capacity_policy,
    provider_capacity_from_settings,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
    QuestionAssessment,
)
from app.services.research_jobs.question_assessment.model_call import (
    QuestionBatchBudget,
    QuestionExecutionBudget,
    QuestionObservationSink,
    classify_execution_error,
    run_governed,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionAccounting,
    QuestionExecutionCancelled,
    QuestionExecutionError,
    QuestionExecutionFailureType,
    QuestionInputRejected,
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    recover_span_input,
    saved_span_input,
)
from app.services.research_jobs.question_assessment import visible_request
from database.crud import claims


_ERROR_CHECKPOINT_TIMEOUT_SECONDS = 2.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuestionAgentDeps:
    """Detached owned context and snapshots; no session or retrieval capability."""

    context: ResearchJobContext
    input: QuestionAssessmentInput
    configuration: AssessmentConfiguration
    form: AnswerForm
    prepared: PreparedCitationInput
    budget: QuestionExecutionBudget


@dataclass(frozen=True)
class ValidatedQuestionCall:
    """Application-resolved result and the accepted successful model-call audit."""

    assessment: QuestionAssessment
    audit: SuccessfulQuestionExecution


class SavedAnswerForm(AbstractCapability[QuestionAgentDeps]):
    """Send the batch's registered answer form and check replies with its parser.

    Pydantic AI generates the output tool's schema from today's classes; this
    replaces it with the saved form, and the tool description with the form's
    own when it has one, so any registered version can run. A
    parser ``ValidationError`` takes the same output-retry path as a schema
    error from Pydantic AI.
    """

    async def prepare_output_tools(
        self, ctx: RunContext[QuestionAgentDeps], tool_defs: list[ToolDefinition]
    ) -> list[ToolDefinition]:
        form = ctx.deps.form
        return [
            replace(
                tool_def,
                parameters_json_schema=form.schema,
                description=form.tool_description or tool_def.description,
            )
            for tool_def in tool_defs
        ]

    async def wrap_output_validate(
        self,
        ctx: RunContext[QuestionAgentDeps],
        *,
        output_context: OutputContext,
        output: Any,
        handler: WrapOutputValidateHandler,
    ) -> ProposedSpanQuestionAssessment:
        proposal = await handler(output)
        return ctx.deps.form.parser.model_validate(proposal.model_dump())


question_agent = Agent(
    deps_type=QuestionAgentDeps,
    output_type=ProposedSpanQuestionAssessment,
    name="sec_question_agent",
    capabilities=[SavedAnswerForm()],
)


@question_agent.instructions
def pinned_instructions(ctx: RunContext[QuestionAgentDeps]) -> str:
    """Use the batch snapshot, without loading current prompt defaults."""
    return ctx.deps.configuration.instructions


def question_model(
    configuration: ModelConfiguration,
) -> OpenAIResponsesModel | OpenAIChatModel:
    """Resolve the pinned LiteLLM route without choosing reasoning defaults.

    Explicit provider-specific settings, including minimal reasoning when the
    selected upstream model supports it, are validated and passed unchanged.
    Unknown routes/settings and external history/tools are rejected.
    """
    model_settings = _question_model_settings(configuration)
    return model_requests.litellm_model(
        configuration.provider_route,
        configuration.model_alias,
        model_requests.litellm_provider(),
        settings=model_settings,
    )


def validate_question_model_settings(configuration: ModelConfiguration) -> None:
    """Reject unsupported model routes and options without creating a provider."""
    _question_model_settings(configuration)


def _question_model_settings(configuration: ModelConfiguration) -> ModelSettings:
    if configuration.provider_route == "litellm/openai":
        settings_type = OpenAIResponsesModelSettings
    elif configuration.provider_route == "litellm/openai-chat":
        settings_type = OpenAIChatModelSettings
    else:
        raise ValueError("Unsupported pinned question model provider route")
    forbidden = {
        "extra_body",
        "openai_native_tools",
        "openai_previous_response_id",
        "openai_conversation_id",
        "openai_context_management",
    }
    keys = set(configuration.model_settings)
    if keys & forbidden or keys - settings_type.__annotations__.keys():
        raise ValueError(
            "Question model settings permit unsupported tools/history/options"
        )
    if configuration.model_settings.get("openai_truncation", "disabled") != "disabled":
        raise ValueError("Question evidence cannot be silently truncated")
    annotations = get_type_hints(settings_type)
    for key, value in configuration.model_settings.items():
        TypeAdapter(
            annotations[key],
            config=ConfigDict(arbitrary_types_allowed=True, strict=True),
        ).validate_python(value)
    # Provider TypedDict keys and each supplied value were checked above.
    model_settings = cast(ModelSettings, configuration.model_settings.copy())
    pinned_output_tokens = configuration.execution_limits.max_output_tokens
    configured_output_tokens = model_settings.get("max_tokens", pinned_output_tokens)
    model_settings["max_tokens"] = min(configured_output_tokens, pinned_output_tokens)
    return model_settings


async def run_question_agent(
    *,
    question_input: QuestionAssessmentInput,
    context: ResearchJobContext,
    configuration: AssessmentConfiguration,
    prepared_input: PreparedCitationInput,
    batch_budget: QuestionBatchBudget | None = None,
    observation_sink: QuestionObservationSink | None = None,
) -> ValidatedQuestionCall:
    """Run an already-authorized nonempty question, validating before publication.

    External callers should use SecQuestionAssessmentRunner for ownership and
    durable commit. This seam accepts detached verified snapshots, never labels.
    The runner assigns execution and attempt IDs when claiming, before model calls.
    """
    question_input, configuration, context = _detached_inputs_or_raise(
        question_input, configuration, context
    )
    try:
        form = answer_form(configuration)
    except ValueError as exc:
        now = datetime.now(timezone.utc)
        raise QuestionExecutionError(
            QuestionExecutionAccounting(
                provider_route=configuration.provider_route
            ).failure(
                failure_type="configuration_error",
                error_type=type(exc).__name__,
                message=str(exc),
                started_at=now,
                completed_at=now,
                model_usage=None,
            )
        ) from exc
    # Reject a prepared view that differs from this question's frozen input.
    recover_span_input(saved_span_input(prepared_input), question_input)
    request = visible_request.model_visible_request(
        context=context, configuration=configuration, prepared=prepared_input
    )
    call = await run_bounded_call(
        question_agent,
        request.prompt,
        output_schema=request.output_schema,
        deps=partial(
            QuestionAgentDeps,
            context,
            question_input,
            configuration,
            form,
            prepared_input,
        ),
        configuration=configuration,
        usage=RunUsage(),
        owner="Question",
        batch_budget=batch_budget,
        observation_sink=observation_sink,
        # Job/claim transitions are control flow, not failed model judgments.
        passthrough_errors=(claims.ResearchJobInactiveError, claims.ClaimLostError),
    )
    return _validated_call(call, question_input, configuration, prepared_input)


def detached_copy[SnapshotT: BaseModel](snapshot: SnapshotT) -> SnapshotT:
    """Copy a caller's snapshot so later changes cannot reach a running call."""
    return type(snapshot).model_validate_json(snapshot.model_dump_json())


def require_input_within_limit(
    prompt: str,
    output_schema: Mapping[str, JsonValue],
    configuration: ModelConfiguration,
    *,
    owner: str,
) -> None:
    """Check a call's prompt, instructions and schema against the input byte limit.

    Raises:
        QuestionInputRejected: The request is larger than the pinned limit.
    """
    size = visible_request.input_byte_size(
        prompt, configuration.instructions, output_schema
    )
    limit = configuration.execution_limits.max_input_bytes
    if size > limit:
        raise QuestionInputRejected(
            f"{owner} input is {size} bytes; the pinned limit is "
            f"{limit} bytes. Reduce the pinned evidence selection "
            "or raise the configured limit; evidence was not truncated."
        )


@dataclass(frozen=True)
class BoundedCall[OutputT]:
    """An accepted model call and the budget that recorded its attempts."""

    result: AgentRunResult[OutputT]
    budget: QuestionExecutionBudget
    started_at: datetime


async def run_bounded_call[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    prompt: str,
    *,
    output_schema: Mapping[str, JsonValue],
    deps: Callable[[QuestionExecutionBudget], DepsT],
    configuration: ModelConfiguration,
    usage: RunUsage,
    owner: str,
    batch_budget: QuestionBatchBudget | None = None,
    observation_sink: QuestionObservationSink | None = None,
    passthrough_errors: tuple[type[Exception], ...] = (),
) -> BoundedCall[OutputT]:
    """Run one model call within the configuration's pinned bounds and shared capacity.

    Pass detached snapshots. The call rejects oversized input and unbounded or
    mismatched configurations before admission, then runs under the pinned
    timeout, request budget and provider capacity, classifying any failure.

    Args:
        agent: The agent to run once, without history or tools.
        prompt: The user prompt; with the instructions and ``output_schema``
            it is the size checked against the input byte limit.
        output_schema: The output schema the model sees.
        deps: Builds the agent's dependencies from the call's budget.
        configuration: The pinned model configuration.
        usage: Accumulates framework usage, readable after a failure.
        owner: Names the caller in failure messages and cleanup logs.
        batch_budget: The durable budget each provider request reserves from.
        observation_sink: Receives attempt observations as they change.
        passthrough_errors: Control-flow errors re-raised unchanged after
            observations are checkpointed.

    Raises:
        QuestionExecutionError: The call failed; it carries the classified failure.
        QuestionExecutionCancelled: The call was cancelled.
    """
    started_at = datetime.now(timezone.utc)
    _require_input_within_limit_or_fail(
        prompt, output_schema, configuration, owner=owner, started_at=started_at
    )
    capacity_client, capacity = _provider_capacity(
        configuration, owner=owner, started_at=started_at
    )
    budget = QuestionExecutionBudget(
        configuration.execution_limits,
        capacity,
        batch_budget=batch_budget,
        provider_route=configuration.provider_route,
        observation_sink=observation_sink,
    )
    timeout_scope = asyncio.timeout(configuration.execution_limits.timeout_seconds)
    try:
        async with timeout_scope, capacity_client:
            result = await run_governed(
                agent,
                prompt,
                deps=deps(budget),
                model=question_model(configuration),
                budget=budget,
                usage=usage,
                owner=owner,
            )
    except passthrough_errors:
        await _checkpoint_after_error(budget)
        raise
    except (Exception, asyncio.CancelledError) as exc:
        raise await _execution_failure(
            exc,
            budget,
            timeout_scope=timeout_scope,
            started_at=started_at,
            owner=owner,
        ) from exc
    return BoundedCall(result, budget, started_at)


def _detached_inputs_or_raise(
    question_input: QuestionAssessmentInput,
    configuration: AssessmentConfiguration,
    context: ResearchJobContext,
) -> tuple[QuestionAssessmentInput, AssessmentConfiguration, ResearchJobContext]:
    """Copy caller snapshots and check that the input belongs to this run.

    Raises:
        ValueError: The evidence is empty or the context differs from the input.
    """
    question_input = detached_copy(question_input)
    configuration = detached_copy(configuration)
    context = detached_copy(context)
    if not question_input.evidence:
        raise ValueError("Empty selected evidence requires deterministic completion")
    if (
        context.model_copy(update={"assessment_batch_id": None})
        != question_input.context
    ):
        raise ValueError("Question run context differs from its verified input")
    return question_input, configuration, context


def _require_input_within_limit_or_fail(
    prompt: str,
    output_schema: Mapping[str, JsonValue],
    configuration: ModelConfiguration,
    *,
    owner: str,
    started_at: datetime,
) -> None:
    try:
        require_input_within_limit(prompt, output_schema, configuration, owner=owner)
    except QuestionInputRejected as exc:
        raise _preflight_failure(
            configuration,
            failure_type="input_rejected",
            error_type="InputSizeLimitExceeded",
            message=str(exc),
            started_at=started_at,
        ) from exc


def _provider_capacity(
    configuration: ModelConfiguration, *, owner: str, started_at: datetime
) -> tuple[Redis, RedisQuestionProviderCapacity]:
    """Return an unopened Redis client and the shared allocation the call pins."""
    try:
        if not configuration.has_bounded_execution_limits:
            raise ValueError(
                f"Historical {owner.lower()} configuration lacks pinned execution "
                "bounds; recover saved results or select a new explicitly "
                "configured batch."
            )
        policy = configured_provider_capacity_policy()
        # Check the pinned policy before a Redis URL error can take precedence.
        if configuration.provider_capacity_policy_id != policy.policy_id:
            raise ValueError(
                "Pinned provider capacity policy is missing or differs from the "
                "configured shared allocation; select an explicitly configured batch."
            )
        return provider_capacity_from_settings(policy)
    except ValueError as exc:
        raise _preflight_failure(
            configuration,
            failure_type="configuration_error",
            error_type=type(exc).__name__,
            message=str(exc),
            started_at=started_at,
        ) from exc


def _preflight_failure(
    configuration: ModelConfiguration,
    *,
    failure_type: QuestionExecutionFailureType,
    error_type: str,
    message: str,
    started_at: datetime,
) -> QuestionExecutionError:
    """Describe a call rejected before admission, with no provider activity."""
    return QuestionExecutionError(
        QuestionExecutionAccounting(
            provider_route=configuration.provider_route
        ).failure(
            failure_type=failure_type,
            error_type=error_type,
            message=message,
            started_at=started_at,
            completed_at=datetime.now(timezone.utc),
            model_usage=None,
        )
    )


async def _execution_failure(
    error: Exception | asyncio.CancelledError,
    budget: QuestionExecutionBudget,
    *,
    timeout_scope: asyncio.Timeout,
    started_at: datetime,
    owner: str,
) -> QuestionExecutionError | QuestionExecutionCancelled:
    """Checkpoint observations, then describe a cancelled, timed-out or failed run."""
    await _checkpoint_after_error(budget)
    completed_at = datetime.now(timezone.utc)
    if isinstance(error, asyncio.CancelledError):
        return QuestionExecutionCancelled(
            budget.failed_execution(
                failure_type="cancelled",
                error_type="CancelledError",
                message=f"{owner} execution was cancelled; no assessment was published.",
                started_at=started_at,
                completed_at=completed_at,
            )
        )
    if isinstance(error, TimeoutError) and timeout_scope.expired():
        failure_type, error_type, message = (
            "timeout",
            f"{owner}Timeout",
            f"{owner} execution exceeded its pinned timeout of "
            f"{budget.limits.timeout_seconds} seconds.",
        )
    else:
        failure_type, error_type, message = classify_execution_error(error, owner=owner)
    return QuestionExecutionError(
        budget.failed_execution(
            failure_type=failure_type,
            error_type=error_type,
            message=message,
            started_at=started_at,
            completed_at=completed_at,
        )
    )


def _validated_call(
    call: BoundedCall[ProposedSpanQuestionAssessment],
    question_input: QuestionAssessmentInput,
    configuration: AssessmentConfiguration,
    prepared: PreparedCitationInput,
) -> ValidatedQuestionCall:
    """Resolve the accepted proposal and audit the successful model call."""
    completed_at = datetime.now(timezone.utc)
    proposal = call.result.output
    assessment = resolve_question_assessment(
        question_input=question_input,
        proposal=proposal,
        prepared=prepared,
    )
    audit = call.budget.successful_execution(
        configuration_digest=configuration.content_digest,
        proposal=proposal,
        prepared_citation=saved_span_input(prepared),
        passage_ref_mapping=local_passage_mapping(
            question_input=question_input,
            proposal=proposal,
            assessment=assessment,
            prepared=prepared,
        ),
        model_messages=json.loads(call.result.all_messages_json()),
        run_usage=call.result.usage,
        started_at=call.started_at,
        completed_at=completed_at,
    )
    return ValidatedQuestionCall(assessment, audit)


async def _checkpoint_after_error(budget: QuestionExecutionBudget) -> None:
    """Bound final diagnostic cleanup while retaining the primary failure."""
    task = create_task(
        budget.checkpoint_observations(), name="question observation checkpoint"
    )
    try:
        done, _ = await wait({task}, timeout=_ERROR_CHECKPOINT_TIMEOUT_SECONDS)
        if not done:
            logger.warning("Question observation checkpoint timed out during cleanup")
            return
        await task
    except (Exception, asyncio.CancelledError) as error:
        logger.warning(
            "Question observation checkpoint failed while handling another error: %s",
            type(error).__name__,
        )
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(async_cleanup.observe_late_result)


@question_agent.output_validator
def validate_proposed_citations(
    ctx: RunContext[QuestionAgentDeps], proposal: ProposedSpanQuestionAssessment
) -> ProposedSpanQuestionAssessment:
    """Feed citation and output-size failures back within output retries."""
    limits = ctx.deps.configuration.execution_limits
    # The budget checked the raw response; the validated proposal can still be
    # larger once defaults are filled and text re-serialized.
    output_bytes = len(proposal.model_dump_json().encode("utf-8"))
    if output_bytes > limits.max_output_bytes:
        feedback = (
            f"Your structured assessment is {output_bytes} bytes, above the "
            f"{limits.max_output_bytes}-byte output limit. Shorten its explanations "
            "and remove unsupported detail while preserving required citations."
        )
        ctx.deps.budget.record_output_issue(
            "output_size", feedback, issue_code="output_size"
        )
        raise ModelRetry(feedback)
    try:
        resolve_question_assessment(
            question_input=ctx.deps.input,
            proposal=proposal,
            prepared=ctx.deps.prepared,
        )
    except ValueError as exc:
        feedback = (
            "Citation validation failed. Correct the selected span IDs or evidence "
            f"reference and return the full assessment: {exc}"
        )
        ctx.deps.budget.record_output_issue(
            "citation",
            feedback,
            issue_code=exc.code if isinstance(exc, CitationValidationError) else None,
        )
        raise ModelRetry(feedback) from exc
    return proposal
