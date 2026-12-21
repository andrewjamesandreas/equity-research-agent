"""Immutable memo-writer policy snapshots, their recovery, and compatibility checks.

``MemoConfiguration`` is the policy every memo run executes, for the
financial writer and the filings-only writer alike. Building a new snapshot
from registered agent defaults belongs to ``configuration_defaults``, which keeps
provider-model imports out of this module.
"""

from collections.abc import Mapping
from typing import Literal, Self, assert_never

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from app.domain.contract_types import NonBlankText, canonical_content_digest
from app.services.research_jobs.research_memo.inputs import (
    MemoInput,
    MemoWriter,
    require_saved_digest,
)


MemoInputVersion = Literal["research-memo-input/v2", "research-memo-input/sec-span/v1"]
FILINGS_ONLY_INPUT_VERSION: MemoInputVersion = "research-memo-input/sec-span/v1"
_WRITER_BY_INPUT_VERSION: Mapping[MemoInputVersion, MemoWriter] = {
    "research-memo-input/v2": MemoWriter.FINANCIAL,
    FILINGS_ONLY_INPUT_VERSION: MemoWriter.FILINGS_ONLY,
}
MemoPromptVersion = Literal[
    "financial-memo/v7", "financial-memo/v8", "filings-only-memo/v1"
]


class MemoModelSettings(BaseModel):
    """Supported writer settings, without mutable nested provider configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    temperature: float | None = Field(ge=0, le=2, allow_inf_nan=False, strict=True)
    openai_reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None


class MemoExecutionLimits(BaseModel):
    """Finite caps for the writer's one request, with no retries.

    Per-request caps bound the prompt and completion. Byte caps measure
    serialized UTF-8 input and output, without truncating evidence. Saved
    snapshots and the memo-run database guard keep the single-value request
    and retry fields, and the unused backoff fields.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_requests: Literal[1]
    max_input_tokens: int = Field(gt=0, strict=True)
    max_output_tokens: int = Field(gt=0, strict=True)
    max_input_tokens_per_request: int = Field(gt=0, strict=True)
    max_output_tokens_per_request: int = Field(gt=0, strict=True)
    input_tokenizer: Literal["cl100k_base", "o200k_base"]
    max_input_bytes: int = Field(gt=0, strict=True)
    max_output_bytes: int = Field(gt=0, strict=True)
    provider_retries: Literal[0]
    output_retries: Literal[0]
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False, strict=True)
    retry_backoff_seconds: float = Field(ge=0, allow_inf_nan=False, strict=True)
    max_retry_backoff_seconds: float = Field(gt=0, allow_inf_nan=False, strict=True)

    @model_validator(mode="after")
    def validate_policy(self) -> "MemoExecutionLimits":
        """Reject request allowances that exceed their totals."""
        if self.max_input_tokens_per_request > self.max_input_tokens:
            raise ValueError("Input per-request token allowance exceeds total budget")
        if self.max_output_tokens_per_request > self.max_output_tokens:
            raise ValueError("Output per-request token allowance exceeds total budget")
        return self


class MemoConfiguration(BaseModel):
    """Exact saved writer policy; a route alias does not pin provider weights.

    The prompt version selects the financial writer (v7 or v8) or the
    filings-only writer. JSON round trips verify the digest without loading
    registry defaults. Every policy field is required on recovery, so missing
    fields cannot gain defaults. Optional presentation pins are omitted when
    absent so snapshots retain their original shape.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    configuration_version: Literal["memo-configuration/v2"]
    input_version: MemoInputVersion
    schema_version: Literal["research-memo/v2"]
    validator_version: Literal["memo-references/v2"]
    prompt_version: MemoPromptVersion
    prompt: NonBlankText
    instructions: NonBlankText
    model_alias: NonBlankText
    provider_route: Literal["litellm/openai-chat", "litellm/openai"]
    model_settings: MemoModelSettings
    execution_limits: MemoExecutionLimits
    provider_search: Literal[False]
    delegation: Literal[False]
    # The memo-run database guard requires the empty tool list in every snapshot.
    allowed_tools: tuple[()]
    sec_input_version: Literal["span-excerpts/v1"]
    financial_evidence_version: Literal["inline-observations/v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    financial_chart_version: Literal["memo-charts/v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    evidence_coverage_version: Literal["evidence-coverage/v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    content_digest: str = ""

    @property
    def writer(self) -> MemoWriter:
        """The writer the saved input version selects; it is not stored."""
        return _WRITER_BY_INPUT_VERSION[self.input_version]

    @model_validator(mode="before")
    @classmethod
    def check_saved_digest(cls, value: object, info: ValidationInfo) -> object:
        """JSON recovery must preserve the original configuration identity."""
        return require_saved_digest(
            value, info, message="Saved memo configuration requires its original digest"
        )

    @model_validator(mode="after")
    def verify_writer_evidence(self) -> Self:
        """Require the inline evidence and presentation pins of each writer."""
        match self.writer:
            case MemoWriter.FILINGS_ONLY:
                if (
                    self.financial_evidence_version is not None
                    or self.financial_chart_version is not None
                    or self.evidence_coverage_version is None
                ):
                    raise ValueError(
                        "Filings-only writing requires SEC evidence coverage alone"
                    )
            case MemoWriter.FINANCIAL:
                if self.financial_evidence_version is None:
                    raise ValueError(
                        "Financial writing requires inline financial evidence"
                    )
                if self.evidence_coverage_version and not self.financial_chart_version:
                    raise ValueError(
                        "Financial evidence coverage requires the inline chart policy"
                    )
            case _:
                assert_never(self.writer)
        return self

    @model_validator(mode="after")
    def verify_digest(self) -> Self:
        """Compute a new snapshot identity or reject changed saved content."""
        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("Memo configuration digest does not match content")
        object.__setattr__(self, "content_digest", digest)
        return self


def recover_financial_configuration(saved_json: str) -> MemoConfiguration:
    """Verify a saved snapshot without consulting or filling current defaults.

    Creation computes a digest, while recovery requires the original digest.
    Missing policy fields, unsupported versions and altered content fail closed.
    """
    return MemoConfiguration.model_validate_json(saved_json)


def validate_memo_compatibility(
    inputs: MemoInput, configuration: MemoConfiguration
) -> MemoConfiguration:
    """Recover the saved policy and reject mixed input and policy contracts.

    The input and the policy must select the same writer; the input then
    checks the policy's version pins under its own rules.

    Returns:
        The policy recovered from its saved JSON, verified for this input.
    """
    verified = recover_financial_configuration(configuration.model_dump_json())
    if inputs.writer is not verified.writer:
        raise ValueError(
            f"Memo input needs the {inputs.writer} writer, but its "
            f"configuration selects the {verified.writer} writer"
        )
    inputs.require_pins(verified)
    return verified
