"""The review and gateway records an operator attaches to a memo evaluation attempt.

The records command validates each JSON file against these schemas before the
store appends it. A review grades the exact retained draft; a gateway record
carries selected spend-log fields, never request or response bodies.
"""

from datetime import datetime
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    model_validator,
)

from app.domain.contract_types import NonBlankText


class Reviewer(BaseModel):
    """Identify the grading actor and the source of its attribution."""

    model_config = ConfigDict(extra="forbid")
    model: NonBlankText | None = None
    reasoning_effort: NonBlankText | None = None
    provider_version: NonBlankText | None = None
    provenance: Literal["user", "provider", "unknown", "human", "code"]


class Score(BaseModel):
    """A counted measure or an explicit qualitative or unavailable outcome."""

    model_config = ConfigDict(extra="forbid")
    numerator: NonNegativeInt | None = None
    denominator: NonNegativeInt | None = None
    outcome: NonBlankText | None = None
    unavailable_reason: NonBlankText | None = None

    @model_validator(mode="after")
    def validate_measure(self) -> Self:
        """Require both counts for a ratio, or an interpretable qualitative result."""
        if (self.numerator is None) != (self.denominator is None):
            raise ValueError("Quantitative scores require both counts")
        if (
            self.numerator is not None
            and self.denominator is not None
            and self.numerator > self.denominator
        ):
            raise ValueError("Numerator exceeds denominator")
        if self.unavailable_reason and (
            self.outcome is not None or self.numerator is not None
        ):
            raise ValueError("An unavailable measure cannot also have a score")
        if self.numerator is None and not (self.outcome or self.unavailable_reason):
            raise ValueError("Missing review outcome")
        return self


class ArtifactReference(BaseModel):
    """Content-addressed private evidence recorded alongside a review."""

    model_config = ConfigDict(extra="forbid")
    key: NonBlankText
    uri: NonBlankText
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class ReviewRecord(BaseModel):
    """Versioned review supplied by a human, conversational reviewer or grader."""

    model_config = ConfigDict(extra="forbid")
    method: NonBlankText
    scope: NonBlankText
    rubric_version: NonBlankText
    reviewer: Reviewer
    scores: dict[str, Score] = Field(min_length=1)
    artifacts: dict[str, ArtifactReference] = Field(default_factory=dict)


class GatewayRecord(BaseModel):
    """Selected fields from a reconciled spend log without request or response bodies."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: NonBlankText
    call_id: str | None = None
    provider_response_id: str | None = None
    status: Literal["success", "failure"]
    started: datetime
    ended: datetime
    model: NonBlankText
    prompt_tokens: NonNegativeInt | None = None
    completion_tokens: NonNegativeInt | None = None
    reasoning_tokens: NonNegativeInt | None = None
    cache_read_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    spend_usd: NonNegativeFloat | None = None
    linkage_evidence: NonBlankText | None = None
