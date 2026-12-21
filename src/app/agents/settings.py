"""LLM Configuration for models"""

from enum import Enum
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIResponsesModel,
    OpenAIResponsesModelSettings,
)
from pydantic_ai.providers.litellm import LiteLLMProvider

from app.config.settings import settings


class AgentThinkingLevel(Enum):
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    FALSE = False


class WebSearchLevel(Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    FALSE = False


class AgentConfig(BaseModel):
    """Configuration for a specific Agent"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: OpenAIResponsesModel | OpenAIChatModel
    max_tokens: int = 4096
    output_retries: int = 3
    temperature: float = 0.0
    thinking: AgentThinkingLevel = AgentThinkingLevel.FALSE
    search: WebSearchLevel = WebSearchLevel.FALSE


def load_prompt(filenamne: str) -> str:
    """Load the agent prompts"""
    path = Path(__file__).parent / "prompts" / filenamne
    return path.read_text(encoding="utf-8")


_litellm_provider = LiteLLMProvider(
    api_base=settings.litellm_base_url,
    api_key=settings.litellm_master_key.get_secret_value(),
)

sec_question_model = OpenAIResponsesModel(
    "gpt-6-luna",
    provider=_litellm_provider,
    settings=OpenAIResponsesModelSettings(
        openai_send_reasoning_ids=False,
        openai_service_tier="default",
    ),
)
memo_writer_model = OpenAIResponsesModel("gpt-6.2-sol", provider=_litellm_provider)

AGENT_REGISTRY = {
    "sec_question": AgentConfig(
        model=sec_question_model,
        max_tokens=12_000,
        output_retries=1,
        thinking=AgentThinkingLevel.XHIGH,
        search=WebSearchLevel.FALSE,
    ),
    "memo_writer": AgentConfig(
        model=memo_writer_model,
        max_tokens=24_000,
        output_retries=0,
        thinking=AgentThinkingLevel.LOW,
        search=WebSearchLevel.FALSE,
    ),
}
