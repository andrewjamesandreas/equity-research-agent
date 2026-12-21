"""Measure a saved run's writer request offline and optionally dispatch it once."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
import json
from time import perf_counter
from uuid import UUID

import httpx
from pydantic import JsonValue
from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart

from app.agents.model_requests import litellm_model, litellm_provider
from app.services.research_jobs.research_memo.writer import (
    MemoWriterResult,
    run_memo_writer,
)
from app.services.research_jobs.research_memo.configuration import (
    MemoExecutionLimits,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.execution_limits import (
    MemoBudgetExceeded,
    MemoExecutionError,
    MemoInputTooLarge,
    MemoOutputTooLarge,
    validate_memo_input_size,
)
from app.services.research_jobs.research_memo.runs import SavedResearchMemoRun
from app.services.research_jobs.research_memo.request import (
    SecProjection,
    preloaded_sec_excerpts,
)
from evaluation.research_memo.report import (
    Failure,
    FailureStage,
    Measurement,
    MemoEvaluationReport,
    Preflight,
    RequestMeasurement,
)

# Each top-level evidence object in the request, measured on its own.
_EVIDENCE_COMPONENTS = ("assessment_input", "financial_analysis", "evidence_coverage")


def _json(value: object) -> str:
    """Render compact, lossless JSON data for a writer request."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _measure_request(raw: bytes, limits: MemoExecutionLimits) -> RequestMeasurement:
    """Measure the complete outbound body and its independently encoded components."""

    def measure(text: str) -> Measurement:
        """Use the saved tokeniser and reject a configured size overrun."""
        size = validate_memo_input_size(text, limits)
        return Measurement(bytes=size.bytes, estimated_tokens=size.estimated_tokens)

    payload = json.loads(raw)
    total = measure(raw.decode())
    messages = payload.get("input", payload.get("messages"))
    content = next(m["content"] for m in messages if m["role"] == "user")
    if isinstance(content, list):
        content = "".join(p["text"] for p in content)
    prompt, separator, data = content.partition("\n{")
    if not separator:
        raise ValueError("Writer request has no saved evidence object")
    evidence = json.loads("{" + data)
    instructions = payload.get("instructions") or _json(
        [m for m in messages if m["role"] != "user"]
    )
    components = {
        "instructions": measure(instructions),
        "prompt": measure(prompt),
        **{
            name: measure(_json(evidence[name]))
            for name in _EVIDENCE_COMPONENTS
            if name in evidence
        },
        "output_schema": measure(_json(payload["tools"])),
    }
    return RequestMeasurement(
        bytes=total.bytes,
        estimated_tokens=total.estimated_tokens,
        sha256=sha256(raw).hexdigest(),
        components=components,
        model=payload["model"],
    )


async def _write(
    saved: SavedResearchMemoRun, sec: SecProjection, client: httpx.AsyncClient
) -> MemoWriterResult:
    """Run the saved run's writer once, sending its HTTP requests through `client`."""
    config = saved.configuration
    return await run_memo_writer(
        inputs=saved.inputs,
        configuration=config,
        load_sec_excerpts=preloaded_sec_excerpts(sec),
        model=litellm_model(
            config.provider_route,
            config.model_alias,
            litellm_provider(http_client=client),
        ),
    )


async def _capture(saved: SavedResearchMemoRun, sec: SecProjection) -> bytes:
    """Render the writer's exact first HTTP request without opening a network connection."""
    bodies: list[bytes] = []

    def intercept(request: httpx.Request) -> httpx.Response:
        """Stop the offline invocation with a non-retryable response."""
        bodies.append(request.content)
        return httpx.Response(
            400, json={"error": {"message": "Offline request captured"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(intercept)) as client:
        try:
            await _write(saved, sec, client)
        except (MemoExecutionError, ModelAPIError):
            if not bodies:
                raise
    if len(bodies) != 1:
        raise ValueError("Offline capture must produce exactly one HTTP request")
    return bodies[0]


def _reasoning_on_wire(wire: bytes) -> str | None:
    """Read the reasoning effort the rendered request actually sends."""
    payload = json.loads(wire)
    return payload.get("reasoning", {}).get("effort", payload.get("reasoning_effort"))


def _record_submission(
    report: MemoEvaluationReport, messages: list[ModelMessage]
) -> None:
    """Keep the provider ID and raw returned draft independently of acceptance."""
    for message in messages:
        if isinstance(message, ModelResponse):
            report.provider_response_id = message.provider_response_id
            report.provider_model = message.model_name
            report.reasoning_tokens = message.usage.details.get("reasoning_tokens")
            for part in message.parts:
                if isinstance(part, ToolCallPart) and part.tool_name == "final_result":
                    try:
                        report.raw_draft = part.args_as_dict()
                    except (ValueError, AssertionError):
                        report.raw_draft = part.args_as_json_str()
                    return


def _citation_review(
    output: ResearchMemoOutput, saved: SavedResearchMemoRun
) -> dict[str, JsonValue]:
    """List the accepted memo's resolved citations for later semantic review."""
    references = saved.inputs.check_references(
        output, validator_version=saved.configuration.validator_version
    )
    return {
        "cited_passages": [str(item) for item in references.cited_passage_ids],
        "cited_financial_evidence": [
            str(item) for item in references.cited_financial_ids
        ],
        "semantic_review": "pending",
    }


async def _dispatch(
    saved: SavedResearchMemoRun,
    sec: SecProjection,
    wire: bytes,
    report: MemoEvaluationReport,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    """Send the preflighted request once and retain the submission even on rejection."""
    count = 0

    async def verify(request: httpx.Request) -> None:
        """Check the exact request and prevent a second HTTP send."""
        nonlocal count
        if count or request.content != wire:
            raise ValueError(
                "Live HTTP request differs from the preflight or was already sent"
            )
        if report.gateway_call_id:
            request.headers["x-litellm-call-id"] = str(report.gateway_call_id)
        count += 1

    async def record_response(response: httpx.Response) -> None:
        """Retain only gateway metadata actually returned for this dispatch."""
        report.gateway_http_status = response.status_code
        if "x-litellm-response-cost" in response.headers:
            report.gateway_reported_cost_usd = response.headers[
                "x-litellm-response-cost"
            ]
        if "x-litellm-model-id" in response.headers:
            report.gateway_deployment_id = response.headers["x-litellm-model-id"]

    async with httpx.AsyncClient(
        transport=transport,
        event_hooks={"request": [verify], "response": [record_response]},
    ) as client:
        with capture_run_messages() as messages:
            usage: dict[str, JsonValue] = {}
            try:
                result = await _write(saved, sec, client)
            except MemoExecutionError as exc:
                usage = dict(exc.model_usage)
                raise
            else:
                usage = dict(result.model_usage)
            finally:
                report.known_usage = {**usage, "requests": count}
                _record_submission(report, messages)
    report.status = "accepted"
    report.resolved_draft = result.output.model_dump(mode="json")
    report.citation_review = _citation_review(result.output, saved)


# The failures a report records; any other exception propagates.
_REPORTED_ERRORS = (
    MemoExecutionError,
    MemoBudgetExceeded,
    MemoInputTooLarge,
    MemoOutputTooLarge,
    TimeoutError,
    ValueError,
    ModelAPIError,
    UnexpectedModelBehavior,
    httpx.TransportError,
)


def _failed_stage(stage: FailureStage, report: MemoEvaluationReport) -> FailureStage:
    """Attribute a dispatch failure to validation once the provider has answered."""
    if stage == "dispatch" and report.provider_response_id:
        return "validation"
    return stage


def _failure(error: Exception, stage: FailureStage) -> Failure:
    """Describe a reported failure without echoing an upstream error body.

    The writer's own failures carry safe diagnostics. Of the rest, only local
    validation and budget errors keep their message; a provider or transport
    error body may include prompt text, so only its type is kept.
    """
    if isinstance(error, MemoExecutionError):
        return Failure(
            stage=stage, type=error.failure.failure_type, message=error.failure.message
        )
    message = (
        str(error)
        if isinstance(error, (ValueError, MemoBudgetExceeded))
        else type(error).__name__
    )
    return Failure(stage=stage, type=type(error).__name__, message=message[:2000])


def _record_settings(preflight: Preflight, saved: SavedResearchMemoRun) -> None:
    """Copy the effective writer settings from the saved policy into the preflight."""
    config = saved.configuration
    limits = config.execution_limits
    preflight.provider_route = config.provider_route
    preflight.reasoning = config.model_settings.openai_reasoning_effort
    preflight.prompt_version = config.prompt_version
    preflight.limits = limits.model_dump(mode="json")
    preflight.tokenizer = limits.input_tokenizer
    preflight.schema_version = config.schema_version
    preflight.validator_version = config.validator_version


async def evaluate_memo(
    saved: SavedResearchMemoRun,
    sec: SecProjection,
    *,
    live: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    checkpoint: Callable[[bytes, Preflight], Awaitable[None]] | None = None,
    gateway_call_id: UUID | None = None,
) -> MemoEvaluationReport:
    """Measure the saved run's writer request offline and optionally send it once.

    The current single-request writer renders the request from the saved policy,
    inputs and SEC excerpts. Runs that pin a retired writer fail preflight.

    Args:
        saved: Original owned run recovered before closing its read session.
        sec: Validated projection from that run's saved question execution audits.
        live: Enable one dispatch after successful preflight.
        transport: Optional synthetic HTTP transport for the dispatch.
        gateway_call_id: Correlate the single dispatch with its durable attempt.
        checkpoint: Durable request reservation callback executed before dispatch.

    Returns:
        Measurements, evidence identities, and validation or failure.
        Token estimates and provider-reported usage occupy distinct fields.
    """
    started = perf_counter()
    preflight = Preflight(
        run_id=saved.id,
        input_digest=saved.input_digest,
        config_digest=saved.configuration.content_digest,
    )
    report = MemoEvaluationReport(
        status="failed",
        failure=None,
        preflight=preflight,
        known_usage={"requests": 0},
        gateway_call_id=gateway_call_id,
        raw_draft=None,
        resolved_draft=None,
        provider_response_id=None,
    )
    stage: FailureStage = "preflight"
    try:
        if saved.input_digest != saved.inputs.content_digest:
            raise ValueError("Saved run and input digest disagree")
        _record_settings(preflight, saved)
        wire = await _capture(saved, sec)
        preflight.request = _measure_request(wire, saved.configuration.execution_limits)
        report.status = "preflight_passed"
        if live:
            preflight.reasoning_on_wire = _reasoning_on_wire(wire)
            if checkpoint is not None:
                stage = "checkpoint"
                await checkpoint(wire, preflight)
            stage = "dispatch"
            await _dispatch(saved, sec, wire, report, transport)
    except _REPORTED_ERRORS as error:
        report.status = "failed"
        report.failure = _failure(error, _failed_stage(stage, report))
    report.elapsed_seconds = perf_counter() - started
    return report
