"""Build retry-free LiteLLM models, measure their requests and close their providers."""

import asyncio
import json
import logging
from typing import Protocol

import httpx
import tiktoken
from pydantic import TypeAdapter
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
)
from pydantic_ai.models import (
    ModelRequestContext,
    ModelRequestParameters,
    create_async_http_client,
)
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.providers.litellm import LiteLLMProvider
from pydantic_ai.settings import ModelSettings

from app.config.settings import settings as app_settings

logger = logging.getLogger(__name__)


def litellm_provider(http_client: httpx.AsyncClient | None = None) -> LiteLLMProvider:
    """Open a configured-gateway provider, owned by the caller, without SDK retries."""
    provider = LiteLLMProvider(
        api_base=app_settings.litellm_base_url,
        api_key=app_settings.litellm_master_key.get_secret_value(),
        http_client=http_client or create_async_http_client(),
    )
    provider.client.max_retries = 0
    return provider


def litellm_model(
    provider_route: str,
    model_alias: str,
    provider: LiteLLMProvider,
    *,
    settings: ModelSettings | None = None,
) -> OpenAIResponsesModel | OpenAIChatModel:
    """Build the route's model on a ``litellm_provider``, with gateway retries off."""
    model_settings = settings.copy() if settings is not None else ModelSettings()
    # The gateway retry loop is independent of the client SDK's retry loop.
    headers = {
        key: value
        for key, value in (model_settings.get("extra_headers") or {}).items()
        if key.lower() != "x-litellm-num-retries"
    }
    headers["x-litellm-num-retries"] = "0"
    model_settings["extra_headers"] = headers
    model_type = (
        OpenAIResponsesModel if provider_route == "litellm/openai" else OpenAIChatModel
    )
    return model_type(model_alias, provider=provider, settings=model_settings)


class ClosableClient(Protocol):
    """A provider transport client whose connections are released by ``close``."""

    async def close(self) -> None: ...


async def close_provider_client(
    client: ClosableClient, *, timeout_seconds: float | None = None
) -> Exception | asyncio.CancelledError | None:
    """Close the client and return, not raise, any cleanup failure.

    With ``timeout_seconds``, a close still running at the deadline is cancelled
    and its ``TimeoutError`` returned. Callers decide whether to log or raise the
    returned failure.
    """
    try:
        async with asyncio.timeout(timeout_seconds):
            await client.close()
    except (Exception, asyncio.CancelledError) as cleanup_error:
        return cleanup_error
    return None


class ProviderWithClient(Protocol):
    """A model provider that owns a closable client."""

    @property
    def client(self) -> ClosableClient: ...


async def close_provider_preserving_primary_error(
    provider: ProviderWithClient | None,
    *,
    primary_error: BaseException | None,
    owner: str,
) -> None:
    """Close the provider's client without replacing a primary error.

    A cleanup failure is raised only when there is no primary error; otherwise it
    is logged as ``"<owner> provider cleanup failed while handling ..."``.
    """
    if provider is None:
        return
    cleanup_error = await close_provider_client(provider.client)
    if cleanup_error is None:
        return
    if primary_error is None:
        raise cleanup_error
    logger.warning(
        "%s provider cleanup failed while handling %s: %s",
        owner,
        type(primary_error).__name__,
        type(cleanup_error).__name__,
    )


def request_text(request_context: ModelRequestContext) -> str:
    """Render the complete request, with schemas, instructions and history, as JSON."""
    return json.dumps(
        {
            "messages": ModelMessagesTypeAdapter.dump_python(
                request_context.messages, mode="json"
            ),
            "parameters": TypeAdapter(ModelRequestParameters).dump_python(
                request_context.model_request_parameters, mode="json"
            ),
        },
        ensure_ascii=False,
    )


def token_count(text: str, tokenizer: str) -> int:
    """Count the text's tokens with the pinned tiktoken encoding."""
    return len(tiktoken.get_encoding(tokenizer).encode(text, disallowed_special=()))


def response_output_bytes(response: ModelResponse) -> int:
    """Count UTF-8 bytes of tool-call arguments, text and thinking in a response."""
    return sum(
        len(part.args_as_json_str().encode("utf-8"))
        if isinstance(part, ToolCallPart)
        else len(part.content.encode("utf-8"))
        for part in response.parts
        if isinstance(part, (ToolCallPart, TextPart, ThinkingPart))
    )
