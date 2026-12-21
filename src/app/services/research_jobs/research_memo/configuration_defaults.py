"""Named prompt bundles and new-run configuration snapshots for the memo writer.

A new memo run pins one of these snapshots; a recovered run uses its saved
configuration instead.
"""

from dataclasses import dataclass
from hashlib import sha256
from typing import Final, Literal, assert_never

from pydantic_ai.models.openai import OpenAIResponsesModel

from app.agents import settings as agent_settings
from app.services.research_jobs.research_memo.configuration import (
    FILINGS_ONLY_INPUT_VERSION,
    MemoConfiguration,
    MemoExecutionLimits,
    MemoInputVersion,
    MemoModelSettings,
    MemoPromptVersion,
)
from app.services.research_jobs.research_memo.inputs import MemoWriter


@dataclass(frozen=True)
class PromptFile:
    """A Markdown file whose exact text is part of a published prompt version."""

    filename: str
    text_sha256: str

    def read(self) -> str:
        """Load the pinned text and raise ValueError if the wording changed."""
        text = agent_settings.load_prompt(self.filename)
        if sha256(text.encode("utf-8")).hexdigest() != self.text_sha256:
            raise ValueError(
                f"Memo prompt component {self.filename!r} differs from its pinned text"
            )
        return text


@dataclass(frozen=True)
class FinancialMemoPrompt:
    """The three component references selected together for one memo prompt."""

    writer: MemoWriter
    task: PromptFile
    writing: PromptFile
    citations: PromptFile
    chart_version: Literal["memo-charts/v1"] | None = None
    evidence_coverage_version: Literal["evidence-coverage/v1"] | None = None


_SENTENCE_CITATIONS = PromptFile(
    "memo_writer_inline_evidence_instructions_v3.md",
    "be30fbe1a61747f8da6f58ba639c0148f4191c6b4c4eae11ce245a4cda7ae6f4",
)

FINANCIAL_MEMO_PROMPT_VERSION: Final = "financial-memo/v7"
EVIDENCE_COVERAGE_PROMPT_VERSION: Final = "financial-memo/v8"
FILINGS_ONLY_PROMPT_VERSION: Final = "filings-only-memo/v1"
FINANCIAL_MEMO_PROMPTS: dict[MemoPromptVersion, FinancialMemoPrompt] = {
    FINANCIAL_MEMO_PROMPT_VERSION: FinancialMemoPrompt(
        writer=MemoWriter.FINANCIAL,
        task=PromptFile(
            "memo_writer_financial_prompt_v7.md",
            "44f63070b3f04a3a9df700459e321176bdf273b1ee5032a5c935dae7de031a15",
        ),
        writing=PromptFile(
            "memo_writer_financial_instructions_v7.md",
            "659f7a55ba97982c1bf17091b3701d20e6ab6d712bf24dcf0259540352abb4b0",
        ),
        citations=_SENTENCE_CITATIONS,
        chart_version="memo-charts/v1",
    ),
    EVIDENCE_COVERAGE_PROMPT_VERSION: FinancialMemoPrompt(
        writer=MemoWriter.FINANCIAL,
        task=PromptFile(
            "memo_writer_financial_prompt_v8.md",
            "6f89e31940c4bfb804c38a12c08d1de7a7f982659c0c3b0214d93977efd996b2",
        ),
        writing=PromptFile(
            "memo_writer_financial_instructions_v8.md",
            "8e79ec2ef47b4a2c76e6ee22b2555547517ffb5a1733ea8c76ca5110b6d22255",
        ),
        citations=_SENTENCE_CITATIONS,
        chart_version="memo-charts/v1",
        evidence_coverage_version="evidence-coverage/v1",
    ),
    FILINGS_ONLY_PROMPT_VERSION: FinancialMemoPrompt(
        writer=MemoWriter.FILINGS_ONLY,
        task=PromptFile(
            "memo_writer_filings_only_prompt.md",
            "8976dd013fb18edc3b470e30fa575217fea6b6efc22c684e19a2f0b7f759f5d7",
        ),
        writing=PromptFile(
            "memo_writer_filings_only_instructions.md",
            "e67bf21516296bd3446cf68114fd9ff517e519a88ed8861a158a13da1acef3b1",
        ),
        citations=PromptFile(
            "memo_writer_filings_only_citations.md",
            "36ce4cacae7034b2fad8b3cad22e5b2ebcc4790c83b2360abcb8756dc5ac8995",
        ),
        evidence_coverage_version="evidence-coverage/v1",
    ),
}


def initial_financial_configuration(
    *, prompt_version: MemoPromptVersion | None = None
) -> MemoConfiguration:
    """Snapshot the registered one-request writer for a new span-based run."""
    registered = agent_settings.AGENT_REGISTRY["memo_writer"]
    if not isinstance(registered.model, OpenAIResponsesModel):
        raise ValueError(
            "The financial memo writer requires the OpenAI Responses route"
        )
    if registered.search is not agent_settings.WebSearchLevel.FALSE:
        raise ValueError("Memo writer provider search must remain disabled")
    if registered.thinking is agent_settings.AgentThinkingLevel.FALSE:
        raise ValueError("The financial memo writer requires a reasoning effort")
    if prompt_version is None:
        prompt_version = FINANCIAL_MEMO_PROMPT_VERSION
    prompt = FINANCIAL_MEMO_PROMPTS[prompt_version]
    input_version, financial_evidence_version = _writer_pins(prompt.writer)
    return MemoConfiguration(
        configuration_version="memo-configuration/v2",
        input_version=input_version,
        schema_version="research-memo/v2",
        validator_version="memo-references/v2",
        prompt_version=prompt_version,
        financial_chart_version=prompt.chart_version,
        evidence_coverage_version=prompt.evidence_coverage_version,
        prompt=prompt.task.read(),
        instructions=prompt.writing.read() + "\n" + prompt.citations.read(),
        model_alias=registered.model.model_name,
        provider_route="litellm/openai",
        model_settings=MemoModelSettings.model_validate(
            {
                "temperature": None,
                "openai_reasoning_effort": registered.thinking.value,
            }
        ),
        allowed_tools=(),
        sec_input_version="span-excerpts/v1",
        financial_evidence_version=financial_evidence_version,
        execution_limits=MemoExecutionLimits(
            max_requests=1,
            max_input_tokens=500_000,
            max_input_tokens_per_request=500_000,
            max_output_tokens=registered.max_tokens,
            max_output_tokens_per_request=registered.max_tokens,
            input_tokenizer="o200k_base",
            max_input_bytes=4_194_304,
            max_output_bytes=262_144,
            provider_retries=0,
            output_retries=0,
            timeout_seconds=600,
            retry_backoff_seconds=0.25,
            max_retry_backoff_seconds=4,
        ),
        provider_search=False,
        delegation=False,
    )


def initial_filings_only_configuration() -> MemoConfiguration:
    """Snapshot the chart-free span writer for a new filings-only run."""
    return initial_financial_configuration(prompt_version=FILINGS_ONLY_PROMPT_VERSION)


def new_run_configuration(writer: MemoWriter) -> MemoConfiguration:
    """Snapshot the current default configuration for a new run of ``writer``."""
    match writer:
        case MemoWriter.FINANCIAL:
            return initial_financial_configuration(
                prompt_version=EVIDENCE_COVERAGE_PROMPT_VERSION
            )
        case MemoWriter.FILINGS_ONLY:
            return initial_filings_only_configuration()
        case _:
            assert_never(writer)


def _writer_pins(
    writer: MemoWriter,
) -> tuple[MemoInputVersion, Literal["inline-observations/v1"] | None]:
    """Return the input version and inline financial evidence a writer reads."""
    match writer:
        case MemoWriter.FINANCIAL:
            return "research-memo-input/v2", "inline-observations/v1"
        case MemoWriter.FILINGS_ONLY:
            return FILINGS_ONLY_INPUT_VERSION, None
        case _:
            assert_never(writer)
