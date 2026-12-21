"""Financial acquisition contracts for one ResearchJob's financial memo inputs.

Sections:

- Selection and recovery: the acquisition policy, the exact Bronze evidence
  selected for one ResearchJob and safe Peer Set request failures, recovered
  without publishing a Financial Analysis Set.
- Category results: raw and durable results for each acquisition category,
  tagged by ``category``, and independent upstream freshness metadata.
  Dispatch on these unions with ``match`` and end it with ``assert_never`` so
  the type checker reports any category left unhandled.
- Availability: the final outcome when financial evidence is unavailable.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.financial_payloads import (
    DurablePeerSetPayload,
    DurableProviderPayload,
    DurableTtmSnapshot,
    ProviderIdentity,
    RawPeerSetPayload,
    RawProviderPayload,
    RawTtmSnapshot,
)


class FinancialAcquisitionPolicy(BaseModel):
    """Pin history, category freshness and finite request budgets for one job."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    annual_observations: int = Field(default=5, ge=1, strict=True)
    quarterly_request_limit: int = Field(default=5, ge=1, strict=True)
    statements_max_age_seconds: int = Field(default=86400, ge=0, strict=True)
    peer_set_max_age_seconds: int = Field(default=604800, ge=0, strict=True)
    ttm_max_age_seconds: int = Field(default=3600, ge=0, strict=True)
    quote_max_age_seconds: int = Field(default=0, ge=0, le=0, strict=True)
    max_concurrency: int = Field(default=4, ge=1, strict=True)
    max_provider_retries: int = Field(default=2, ge=0, strict=True)
    max_requests: int = Field(default=400, ge=1, strict=True)
    max_ttm_companies: int = Field(default=100, ge=1, strict=True)
    timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False, strict=True)


class PeerSetRequestFailure(BaseModel):
    """Safe diagnostics for an exhausted optional Peer Set request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: ProviderIdentity
    subject_symbol: str
    requested_at: AwareDatetime
    observed_at: AwareDatetime | None = None
    failure_kind: Literal["http", "transport"]
    http_status: int | None = Field(default=None, strict=True)
    retryable: bool = Field(strict=True)

    @model_validator(mode="after")
    def validate_failure(self) -> Self:
        if (
            not self.subject_symbol
            or self.subject_symbol != self.subject_symbol.strip().upper()
        ):
            raise ValueError("Peer Set failure subject must be canonical")
        if self.failure_kind == "http":
            if (
                self.http_status is None
                or not 400 <= self.http_status <= 599
                or self.observed_at is None
            ):
                raise ValueError(
                    "Peer Set HTTP failure requires response status and observation time"
                )
            if self.observed_at < self.requested_at:
                raise ValueError("Peer Set response cannot precede its request")
        elif self.http_status is not None or self.observed_at is not None:
            raise ValueError("Peer Set transport failure cannot invent a response")
        return self


class SavedPeerSetRequestFailure(PeerSetRequestFailure):
    """Stable identity for the selected optional Peer Set failure."""

    id: UUID


class SelectedFinancialPayloads(BaseModel):
    """One immutable application-owned selection of exact Bronze payloads."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    payload_ids: tuple[int, ...]


class SelectedTtmCompany(BaseModel):
    """A requested company's pending work or final, exact acquisition outcome."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    symbol: str
    outcome: DurableTtmSnapshot | None


class SavedFinancialAcquisitions(BaseModel):
    """Recover selected evidence without publishing a Financial Analysis Set."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    research_job_id: UUID
    policy: FinancialAcquisitionPolicy
    statement_history: SelectedFinancialPayloads | None = None
    quote: SelectedFinancialPayloads | None = None
    peer_set: DurablePeerSetPayload | None = None
    peer_set_failure: SavedPeerSetRequestFailure | None = None
    ttm_companies: tuple[SelectedTtmCompany, ...] = ()


class FinancialAcquisitionCategory(StrEnum):
    STATEMENTS = "statement_history"
    QUOTE = "quote"
    PEERS = "peer_set"
    TTM = "ttm"


_Category = FinancialAcquisitionCategory


class FinancialAcquisitionFreshness(BaseModel):
    """An actual upstream check, distinct from observation and evidence changes."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: UUID
    checked_at: AwareDatetime
    content_digest: str
    content_changed_at: AwareDatetime
    reporting_periods: tuple[str, ...]
    reporting_period_changed_at: AwareDatetime | None
    latest_filing_at: AwareDatetime | None = None
    source_check_id: UUID | None = None


def _require_one_peer_set_outcome(peer_set: object, failure: object) -> None:
    if (peer_set is None) == (failure is None):
        raise ValueError("A Peer Set acquisition needs a response or a failure")


class RawStatementsAcquisition(BaseModel):
    """Provider statement-history responses, before owned persistence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Literal[_Category.STATEMENTS] = _Category.STATEMENTS
    payloads: tuple[RawProviderPayload, ...]


class RawQuoteAcquisition(BaseModel):
    """One provider quote response, before owned persistence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Literal[_Category.QUOTE] = _Category.QUOTE
    payload: RawProviderPayload


class RawPeerSetAcquisition(BaseModel):
    """A provider Peer Set response or its safe request failure."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Literal[_Category.PEERS] = _Category.PEERS
    peer_set: RawPeerSetPayload | None = None
    peer_set_failure: PeerSetRequestFailure | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        _require_one_peer_set_outcome(self.peer_set, self.peer_set_failure)
        return self


class RawTtmAcquisition(BaseModel):
    """One company's TTM outcome, including an unavailable or failed request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: Literal[_Category.TTM] = _Category.TTM
    ttm: RawTtmSnapshot


RawFinancialAcquisition = Annotated[
    RawStatementsAcquisition
    | RawQuoteAcquisition
    | RawPeerSetAcquisition
    | RawTtmAcquisition,
    Field(discriminator="category"),
]
"""One provider response category, before owned persistence."""


class _SelectedAcquisition(BaseModel):
    """Exact job-owned evidence, returned after its selection is committed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    research_job_id: UUID
    symbol: str
    freshness: FinancialAcquisitionFreshness | None = None


class StatementsMemoAcquisition(_SelectedAcquisition):
    category: Literal[_Category.STATEMENTS] = _Category.STATEMENTS
    payloads: tuple[DurableProviderPayload, ...]


class QuoteMemoAcquisition(_SelectedAcquisition):
    category: Literal[_Category.QUOTE] = _Category.QUOTE
    payload: DurableProviderPayload

    @property
    def payloads(self) -> tuple[DurableProviderPayload]:
        """Expose the single quote in the shape payload interpreters accept."""
        return (self.payload,)


class PeerSetMemoAcquisition(_SelectedAcquisition):
    category: Literal[_Category.PEERS] = _Category.PEERS
    peer_set: DurablePeerSetPayload | None = None
    peer_set_failure: SavedPeerSetRequestFailure | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        _require_one_peer_set_outcome(self.peer_set, self.peer_set_failure)
        return self


class TtmMemoAcquisition(_SelectedAcquisition):
    category: Literal[_Category.TTM] = _Category.TTM
    ttm: DurableTtmSnapshot


MemoAcquisition = Annotated[
    StatementsMemoAcquisition
    | QuoteMemoAcquisition
    | PeerSetMemoAcquisition
    | TtmMemoAcquisition,
    Field(discriminator="category"),
]
"""Exact job-owned evidence for one category, after its selection commits."""


class FinancialUnavailableReason(StrEnum):
    """Stable, credential-safe reasons for proceeding without financial evidence."""

    MISSING_COVERAGE = "missing_coverage"
    CREDENTIAL_FAILURE = "credential_failure"
    SUBSCRIPTION_EXCLUDED = "subscription_excluded"
    ACCESS_DENIED = "access_denied"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_SERVICE_FAILURE = "provider_service_failure"
    PROVIDER_TRANSPORT = "provider_transport"
    PROVIDER_DEADLINE = "provider_deadline"


@dataclass(frozen=True)
class FinancialAvailabilityFailure:
    """Safe details from the provider operation or required coverage check."""

    reason: FinancialUnavailableReason
    category: FinancialAcquisitionCategory
    http_status: int | None = None


@dataclass(frozen=True)
class FinancialUnavailable:
    """The final absence of a Financial Analysis Set for one owned ResearchJob."""

    research_job_id: UUID
    failure: FinancialAvailabilityFailure

    @property
    def reason(self) -> FinancialUnavailableReason:
        return self.failure.reason


class FinancialEvidenceUnavailable(Exception):
    """A required financial input cannot be obtained for this preparation."""

    def __init__(self, failure: FinancialAvailabilityFailure) -> None:
        self.failure = failure
        super().__init__(
            f"Financial evidence unavailable ({failure.category}, {failure.reason})"
        )


class FinancialOutcomeAlreadySelected(Exception):
    """Another delivery selected the final financial outcome."""
