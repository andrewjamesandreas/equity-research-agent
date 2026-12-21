"""A stateless one-request writer over saved evidence that owns its model transport."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
import logging
import sys
from typing import Literal
from uuid import UUID

import httpx
from pydantic import JsonValue
from pydantic_ai import Agent, AgentRunResult, ModelRetry, RunContext, ToolOutput
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.models import Model
from pydantic_ai.models.openai import (
    OpenAIChatModelSettings,
    OpenAIResponsesModelSettings,
)

from app.agents import model_requests
from app.domain import financial_analysis_sets
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
    validate_memo_compatibility,
)
from app.services.research_jobs.research_memo.charts import (
    ResolvedMemoChart,
    resolve_memo_charts,
    without_chart_markers,
)
from app.services.research_jobs.research_memo.output import (
    ChartMemoDraft,
    MemoDraft,
    MemoReferenceError,
    ResearchMemoOutput,
    within_output_cap,
)
from app.services.research_jobs.research_memo.evidence_coverage import (
    MemoEvidenceCoverage,
)
from app.services.research_jobs.research_memo.execution_limits import (
    MemoBudgetExceeded,
    MemoExecutionBudget,
    MemoExecutionCancelled,
    MemoExecutionError,
    MemoInputTooLarge,
    MemoOutputTooLarge,
)
from app.services.research_jobs.research_memo.inputs import MemoInput
from app.services.research_jobs.research_memo.runs import ResearchMemoFailure
from app.services.research_jobs.research_memo.request import (
    MemoWriterDeps,
    SecExcerptLoader,
    build_writer_request,
    resolve_sec_citations,
)

logger = logging.getLogger(__name__)

TRANSPORT_CLEANUP_SECONDS = 5.0


@dataclass(frozen=True)
class MemoWriterResult:
    """Accepted writer output and observed provider usage, detached from transport."""

    output: ResearchMemoOutput
    model_usage: dict[str, JsonValue]


async def run_memo_writer(
    *,
    inputs: MemoInput,
    configuration: MemoConfiguration,
    model: Model,
    load_sec_excerpts: SecExcerptLoader,
) -> MemoWriterResult:
    """Invoke the writer with complete input and a caller-owned, retry-free model.

    The saved policy allows one request, which must submit the structured memo.
    The result's usage totals actual dispatches and only response-reported
    token usage; missing usage never becomes an estimate or an invented zero.
    A caller holding the SEC excerpts passes request.preloaded_sec_excerpts.
    Expected failures raise MemoExecutionError with safe diagnostics and known
    usage. Cancellation propagates with the same evidence through
    MemoExecutionCancelled. The SEC excerpt read shares the model deadline and
    closes its session before dispatch. The caller builds the model with
    litellm_model, so nothing retries, and owns model transport cleanup.

    Raises:
        ValueError: The policy differs from the input, or the SEC excerpts
            were projected from other inputs.
    """
    configuration = validate_memo_compatibility(inputs, configuration)
    limits = configuration.execution_limits
    budget = MemoExecutionBudget(limits)
    try:
        async with (timeout_scope := asyncio.timeout(limits.timeout_seconds)):
            prompt, deps = await build_writer_request(
                inputs, configuration, load_sec_excerpts
            )
            result = await _invoke(prompt, deps, model, budget)
    except asyncio.CancelledError as exc:
        raise MemoExecutionCancelled(
            ResearchMemoFailure.from_error(
                "cancelled", exc, "Memo invocation was cancelled."
            ),
            budget.model_usage(),
        ) from exc
    except TimeoutError as exc:
        failure = (
            ResearchMemoFailure.from_error(
                "timeout", exc, "Memo invocation exceeded its overall timeout."
            )
            if timeout_scope.expired()
            else ResearchMemoFailure.from_error(
                "provider_failure", exc, "Memo provider timed out."
            )
        )
        raise MemoExecutionError(failure, budget.model_usage()) from exc
    except _CLASSIFIED_ERRORS as exc:
        failure_type, message = next(
            classified
            for error_type, classified in _FAILURE_BY_ERROR.items()
            if isinstance(exc, error_type)
        )
        raise MemoExecutionError(
            ResearchMemoFailure.from_error(failure_type, exc, message or str(exc)),
            budget.model_usage(),
        ) from exc
    return MemoWriterResult(result.output, budget.model_usage())


async def write_memo(
    *,
    inputs: MemoInput,
    configuration: MemoConfiguration,
    load_sec_excerpts: SecExcerptLoader,
) -> MemoWriterResult:
    """Run the writer over the saved model route, then close its transport.

    Cleanup never discards an accepted result or replaces a primary writer
    error (including cancellation) with a transport error, unless cleanup
    itself was cancelled.
    """
    provider = model_requests.litellm_provider()
    call = None
    try:
        call = await run_memo_writer(
            inputs=inputs,
            configuration=configuration,
            load_sec_excerpts=load_sec_excerpts,
            model=model_requests.litellm_model(
                configuration.provider_route, configuration.model_alias, provider
            ),
        )
        return call
    finally:
        primary_error = sys.exception()
        cleanup_error = await model_requests.close_provider_client(
            provider.client, timeout_seconds=TRANSPORT_CLEANUP_SECONDS
        )
        if cleanup_error is not None:
            logger.warning(
                "Memo provider cleanup failed for run input %s: %s (primary=%s)",
                inputs.assessment_set_id,
                type(cleanup_error).__name__,
                type(primary_error).__name__ if primary_error is not None else "none",
            )
            # Raise only if cleanup was cancelled while the writer itself was not;
            # a primary MemoExecutionCancelled is the writer's own cancellation.
            if isinstance(cleanup_error, asyncio.CancelledError) and not isinstance(
                primary_error, asyncio.CancelledError
            ):
                raise _cleanup_cancellation(
                    cleanup_error, primary_error, call
                ) from cleanup_error


def _cleanup_cancellation(
    cleanup_error: BaseException,
    primary_error: BaseException | None,
    call: MemoWriterResult | None,
) -> MemoExecutionCancelled:
    """Describe a cancelled cleanup with the writer usage known so far.

    Usage comes from the primary MemoExecutionError, else the accepted call.
    """
    usage: dict[str, JsonValue] = {"requests": 0} if call is None else call.model_usage
    if isinstance(primary_error, MemoExecutionError):
        usage = primary_error.model_usage
    return MemoExecutionCancelled(
        ResearchMemoFailure.from_error(
            "cancelled",
            cleanup_error,
            "Memo invocation was cancelled during provider cleanup.",
        ),
        usage,
    )


_ClassifiedFailureType = Literal[
    "input_too_large",
    "output_too_large",
    "budget_exhausted",
    "invalid_output",
    "provider_failure",
]
_PROVIDER_FAILURE = "Memo provider request failed within its saved retry allowance."

# Ordered by precedence: the first matching type classifies the failure. A None
# message keeps the exception's own safe text.
_FAILURE_BY_ERROR: Mapping[
    type[Exception], tuple[_ClassifiedFailureType, str | None]
] = {
    MemoInputTooLarge: ("input_too_large", None),
    MemoOutputTooLarge: ("output_too_large", None),
    MemoBudgetExceeded: ("budget_exhausted", None),
    UnexpectedModelBehavior: (
        "invalid_output",
        "Memo output failed schema or citation checks within its saved correction limit.",
    ),
    ModelAPIError: ("provider_failure", _PROVIDER_FAILURE),
    httpx.TransportError: ("provider_failure", _PROVIDER_FAILURE),
    ConnectionError: ("provider_failure", _PROVIDER_FAILURE),
}
_CLASSIFIED_ERRORS = tuple(_FAILURE_BY_ERROR)


def _require_fits(output: ResearchMemoOutput, cap: int) -> ResearchMemoOutput:
    if not within_output_cap(output, cap):
        raise MemoOutputTooLarge(
            "Complete memo prose exceeds the saved output-byte cap"
        )
    return output


def _complete_with_coverage(
    validated: ResearchMemoOutput,
    memo_text: str,
    charts: tuple[ResolvedMemoChart, ...] = (),
    *,
    coverage: MemoEvidenceCoverage | None,
    financial: financial_analysis_sets.FinancialAnalysisSet | None,
    cited_ids: tuple[UUID, ...] = (),
) -> ResearchMemoOutput:
    """Add the saved coverage disclosures; the model retries an unsupported section."""
    if coverage is not None:
        try:
            memo_text = coverage.complete_memo(
                memo_text, financial, cited_ids=cited_ids, charts=charts
            )
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
    return validated.model_copy(update={"research_memo": memo_text, "charts": charts})


def _largest_output_within_cap(
    text: str,
    prose: str,
    charts: tuple[ResolvedMemoChart, ...],
    complete: Callable[[str, tuple[ResolvedMemoChart, ...]], ResearchMemoOutput],
    cap: int,
) -> ResearchMemoOutput:
    """Keep every chart that fits, trying them greedily in their given order."""
    output = complete(text, charts)
    if within_output_cap(output, cap):
        return output
    # Expansion of saved evidence can cost more bytes than the provider proposal.
    output = _require_fits(complete(prose, ()), cap)
    all_ids = {chart.id for chart in charts}
    kept: set[str] = set()
    for chart in charts:
        candidate_text = without_chart_markers(text, all_ids - kept - {chart.id})
        candidate = complete(candidate_text, (*output.charts, chart))
        if within_output_cap(candidate, cap):
            output = candidate
            kept.add(chart.id)
    return output


def _submit_filings_only_memo(
    ctx: RunContext[MemoWriterDeps], draft: MemoDraft
) -> ResearchMemoOutput:
    """Submit the complete SEC-only memo, completed with its coverage disclosures."""
    validated, _ = _validate_memo_output(ctx, ResearchMemoOutput(**draft.model_dump()))
    output = _complete_with_coverage(
        validated,
        validated.research_memo,
        coverage=ctx.deps.evidence_coverage,
        financial=None,
    )
    return _require_fits(
        output, ctx.deps.configuration.execution_limits.max_output_bytes
    )


def _submit_chart_memo(
    ctx: RunContext[MemoWriterDeps], draft: ChartMemoDraft
) -> ResearchMemoOutput:
    """Submit the complete memo with optional evidence-backed charts in this request."""
    # Check the authored prose before stripping optional markers, so invalid
    # citation syntax cannot be hidden inside a rejected chart.
    validated, cited_ids = _validate_memo_output(
        ctx, ResearchMemoOutput(**draft.model_dump(exclude={"charts"}))
    )
    coverage = ctx.deps.evidence_coverage
    text = validated.research_memo
    cap = ctx.deps.configuration.execution_limits.max_output_bytes
    if coverage is None and not draft.charts and "[[chart:" not in text:
        # Resolving SEC labels to passage IDs can grow a response that fit.
        return _require_fits(validated, cap)
    snapshot = ctx.deps.inputs.financial_snapshot()
    if snapshot is None:
        raise ValueError("Memo charts require selected financial inputs")
    text, charts = resolve_memo_charts(text, draft.charts, snapshot)
    prose = without_chart_markers(text, {c.id for c in charts}) if charts else text
    if not prose.strip():
        raise ModelRetry("The memo must contain prose in addition to any chart markers")
    complete = partial(
        _complete_with_coverage,
        validated,
        coverage=coverage,
        financial=snapshot,
        cited_ids=cited_ids,
    )
    return _largest_output_within_cap(text, prose, charts, complete, cap)


_filings_only_submission = ToolOutput(_submit_filings_only_memo, name="final_result")
_chart_submission = ToolOutput(_submit_chart_memo, name="final_result")


memo_writer = Agent(
    deps_type=MemoWriterDeps,
    output_type=_filings_only_submission,
    name="research_memo_writer",
)


@memo_writer.instructions
def pinned_instructions(ctx: RunContext[MemoWriterDeps]) -> str:
    """Use saved instructions without looking up registry or prompt defaults."""
    return ctx.deps.configuration.instructions


def _validate_memo_output(
    ctx: RunContext[MemoWriterDeps], output: ResearchMemoOutput
) -> tuple[ResearchMemoOutput, tuple[UUID, ...]]:
    """Reject invalid citations after Pydantic's structural checks.

    The writer has no output retries, so a ModelRetry fails the invocation as
    invalid output.
    """
    try:
        output = resolve_sec_citations(output, ctx.deps.sec_labels)
    except ValueError as exc:
        raise ModelRetry(str(exc)) from exc
    try:
        references = ctx.deps.inputs.check_references(
            output, validator_version=ctx.deps.configuration.validator_version
        )
    except MemoReferenceError as exc:
        raise ModelRetry(f"Evidence reference validation failed: {exc}") from exc
    return output, references.cited_financial_ids


def _memo_model_settings(
    configuration: MemoConfiguration,
) -> OpenAIChatModelSettings:
    """Build pinned route and reasoning settings for one invocation."""
    model_settings: OpenAIChatModelSettings = OpenAIChatModelSettings(
        max_tokens=configuration.execution_limits.max_output_tokens_per_request,
        openai_reasoning_effort=configuration.model_settings.openai_reasoning_effort,
    )
    if configuration.model_settings.temperature is not None:
        model_settings["temperature"] = configuration.model_settings.temperature
    if configuration.provider_route == "litellm/openai":
        model_settings = OpenAIResponsesModelSettings(
            **model_settings, openai_send_reasoning_ids=False
        )
    return model_settings


async def _invoke(
    prompt: str,
    deps: MemoWriterDeps,
    model: Model,
    budget: MemoExecutionBudget,
) -> AgentRunResult[ResearchMemoOutput]:
    """Send the one writer request under the saved policy's output and limits."""
    configuration = deps.configuration
    return await memo_writer.run(
        prompt,
        output_type=(
            _chart_submission
            if configuration.financial_chart_version
            else _filings_only_submission
        ),
        model=model,
        model_settings=_memo_model_settings(configuration),
        deps=deps,
        message_history=[],
        retries={"output": configuration.execution_limits.output_retries},
        capabilities=[budget],
    )
