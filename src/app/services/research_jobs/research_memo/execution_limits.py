"""The writer's complete-input size check and one-request budget capability."""

import asyncio
from dataclasses import dataclass

import httpx
from pydantic import JsonValue, TypeAdapter
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapModelRequestHandler
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from app.agents import model_requests
from app.services.research_jobs.research_memo.configuration import MemoExecutionLimits
from app.services.research_jobs.research_memo.runs import ResearchMemoFailure


@dataclass(frozen=True)
class MemoInputSize:
    """Serialized UTF-8 bytes and a pinned-tokenizer estimate, not provider usage."""

    bytes: int
    estimated_tokens: int


class MemoInputTooLarge(ValueError):
    """The complete input exceeds a saved cap and must not be truncated."""

    def __init__(self, limit_name: str, *, actual: int, maximum: int) -> None:
        self.limit_name = limit_name
        self.actual = actual
        self.maximum = maximum
        super().__init__(
            f"Complete memo input exceeds {limit_name}: {actual} > {maximum}; "
            "evidence must not be truncated"
        )


def validate_memo_input_size(
    content: str, limits: MemoExecutionLimits
) -> MemoInputSize:
    """Measure complete serialized input or reject it without modifying the text.

    Callers supply the full request text, including prompt, instructions and
    complete evidence. Bounded execution also checks the total input-token cap.
    """
    input_bytes = len(content.encode("utf-8"))
    if input_bytes > limits.max_input_bytes:
        raise MemoInputTooLarge(
            "max_input_bytes", actual=input_bytes, maximum=limits.max_input_bytes
        )
    input_tokens = model_requests.token_count(content, limits.input_tokenizer)
    if input_tokens > limits.max_input_tokens_per_request:
        raise MemoInputTooLarge(
            "max_input_tokens_per_request",
            actual=input_tokens,
            maximum=limits.max_input_tokens_per_request,
        )
    return MemoInputSize(bytes=input_bytes, estimated_tokens=input_tokens)


def _known_response_token_usage(usage: RequestUsage) -> dict[str, int]:
    """Detach only response-reported token usage, leaving missing usage unknown."""
    if not usage.has_values():
        return {}
    return {
        name: value
        for name, value in TypeAdapter(RequestUsage)
        .dump_python(usage, mode="json")
        .items()
        if "tokens" in name and isinstance(value, int)
    }


class MemoExecutionError(RuntimeError):
    """A bounded writer failure with safe diagnostics and known provider usage."""

    def __init__(
        self, failure: ResearchMemoFailure, model_usage: dict[str, JsonValue]
    ) -> None:
        self.failure = failure
        self.model_usage = model_usage
        super().__init__(failure.message)


class MemoExecutionCancelled(asyncio.CancelledError):
    """Cancellation remains control flow while carrying durable diagnostics."""

    def __init__(
        self, failure: ResearchMemoFailure, model_usage: dict[str, JsonValue]
    ) -> None:
        self.failure = failure
        self.model_usage = model_usage
        super().__init__(failure.message)


class MemoBudgetExceeded(RuntimeError):
    """Actual work or a new reservation would exceed the saved invocation caps."""


class MemoOutputTooLarge(ValueError):
    """The complete model response exceeds the output cap; nothing is truncated."""


@dataclass
class MemoExecutionBudget(AbstractCapability[object]):
    """One invocation's request, token and byte budget, with no provider retries.

    Reservations use pinned-tokenizer input estimates and completion allowances.
    Provider-reported usage reconciles responses; unobserved usage remains reserved
    conservatively without being presented as measured usage in diagnostics.
    Each response must submit exactly one structured memo.
    """

    limits: MemoExecutionLimits
    requests: int = 0
    input_tokens_spent: int = 0
    output_tokens_spent: int = 0

    def __post_init__(self) -> None:
        super().__init__()
        self._known_usage: dict[str, JsonValue] = {}

    def model_usage(self) -> dict[str, JsonValue]:
        """Detach actual dispatch counts and only provider-reported token usage."""
        return {"requests": self.requests, **self._known_usage}

    def _reserve(self, request_context: ModelRequestContext) -> tuple[int, int]:
        size = validate_memo_input_size(
            model_requests.request_text(request_context), self.limits
        )
        if (
            self.input_tokens_spent + size.estimated_tokens
            > self.limits.max_input_tokens
        ):
            raise MemoBudgetExceeded(
                "Complete memo request exceeds remaining input-token budget; evidence was not truncated"
            )
        output_tokens = min(
            self.limits.max_output_tokens_per_request,
            self.limits.max_output_tokens - self.output_tokens_spent,
        )
        if output_tokens <= 0:
            raise MemoBudgetExceeded("Memo exhausted its output-token budget")
        return size.estimated_tokens, output_tokens

    def _record_response(
        self, response: ModelResponse, *, input_tokens: int, output_tokens: int
    ) -> None:
        usage = response.usage
        self.input_tokens_spent += max(usage.input_tokens, input_tokens) - input_tokens
        self.output_tokens_spent += usage.output_tokens or output_tokens
        for name, value in _known_response_token_usage(usage).items():
            previous = self._known_usage.get(name, 0)
            if isinstance(previous, int):
                self._known_usage[name] = previous + value
        if (
            usage.input_tokens > self.limits.max_input_tokens_per_request
            or usage.output_tokens > output_tokens
            or self.input_tokens_spent > self.limits.max_input_tokens
            or self.output_tokens_spent > self.limits.max_output_tokens
        ):
            raise MemoBudgetExceeded(
                "Provider usage exceeded the saved memo token budget"
            )
        if (
            model_requests.response_output_bytes(response)
            > self.limits.max_output_bytes
        ):
            raise MemoOutputTooLarge(
                "Complete memo response exceeds the saved output-byte cap; output was not truncated"
            )

    async def wrap_model_request(
        self,
        ctx: RunContext[object],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        input_tokens, output_tokens = self._reserve(request_context)
        settings: ModelSettings = (
            request_context.model_settings.copy()
            if request_context.model_settings is not None
            else {}
        )
        settings["max_tokens"] = output_tokens
        request_context.model_settings = settings
        self.requests += 1
        self.input_tokens_spent += input_tokens
        try:
            response = await handler(request_context)
        except asyncio.CancelledError:
            raise
        except (
            ModelAPIError,
            httpx.TransportError,
            ConnectionError,
            TimeoutError,
        ) as error:
            # No response to an ambiguous transport failure can tell us how much
            # output was generated. Reserve the allowance, never invent usage.
            if not isinstance(error, ModelHTTPError):
                self.output_tokens_spent += output_tokens
            raise
        self._record_response(
            response, input_tokens=input_tokens, output_tokens=output_tokens
        )
        if [call.tool_name for call in response.tool_calls] != ["final_result"]:
            raise UnexpectedModelBehavior(
                "The one-request memo writer must submit exactly one final_result"
            )
        return response
