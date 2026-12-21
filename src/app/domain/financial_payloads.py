"""Provider payload contracts shared by adapters, persistence and preparation.

Sections:

- Provider identity: supported providers and payload domains.
- Provider Payloads: raw and durable Bronze endpoint responses.
- TTM snapshots: one company's trailing-twelve-month acquisition evidence.
- Peer Set: provider peer membership, its retained evidence and exclusions.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)


class ProviderIdentity(StrEnum):
    """Supported external data providers."""

    FMP = "FMP"


class ProviderPayloadDomain(StrEnum):
    """Controlled vocabulary for provider payload domains."""

    FINANCIAL = "financial"
    MARKET = "market"
    ECONOMIC = "economic"


class RawProviderPayload(BaseModel):
    """Raw provider endpoint response for Bronze ingestion.

    Bronze retains the raw response. Financial preparation interprets the
    payloads selected for each ResearchJob.
    """

    provider: ProviderIdentity
    domain: str
    dataset: str
    raw_data: Any
    request_params: dict[str, Any] = Field(default_factory=dict)
    symbol: str | None = None
    country: str | None = None
    observed_at: datetime | None = Field(
        default=None,
        description="Original provider response observation time, unchanged on reuse.",
    )
    source_provider_payload_id: int | None = Field(
        default=None,
        description="Original Bronze payload identity when reusing stored evidence.",
    )


class DurableProviderPayload(RawProviderPayload):
    """Database-independent snapshot of a stored Bronze Provider Payload."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    research_job_id: UUID


class TtmAcquisitionStatus(StrEnum):
    SUCCESS = "success"
    UNAVAILABLE = "unavailable"
    REQUEST_FAILED = "request_failed"


class TtmRequestFailureKind(StrEnum):
    HTTP = "http"
    TRANSPORT = "transport"


class RawTtmSnapshot(BaseModel):
    """Unchanged response and credential-safe request outcome; no fiscal dates.

    An empty successful response is unavailable coverage. Request failure
    retains a bounded failure category and status, never exception text or URLs.
    A transport failure has no response and therefore no observation timestamp.
    """

    model_config = ConfigDict(frozen=True)

    provider: ProviderIdentity
    dataset: str
    symbol: str
    request_params: dict[str, str]
    requested_at: datetime
    observed_at: datetime | None
    status: TtmAcquisitionStatus
    raw_data: JsonValue
    source_ttm_snapshot_id: int | None = None
    failure_kind: TtmRequestFailureKind | None = None
    http_status: int | None = None
    retryable: bool | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if not self.symbol or self.symbol != self.symbol.strip().upper():
            raise ValueError("TTM symbol must be nonempty and canonical")
        if self.request_params != {"symbol": self.symbol}:
            raise ValueError(
                "TTM request metadata must contain only its company symbol"
            )
        for timestamp in (self.requested_at, self.observed_at):
            if timestamp is not None and timestamp.utcoffset() is None:
                raise ValueError("TTM acquisition timestamps must have a timezone")
        if self.observed_at is not None and self.observed_at < self.requested_at:
            raise ValueError("TTM observation cannot precede the request")
        if self.status == TtmAcquisitionStatus.REQUEST_FAILED:
            if self.failure_kind is None or self.retryable is None:
                raise ValueError("TTM request failure requires safe diagnostics")
            if self.failure_kind == TtmRequestFailureKind.HTTP:
                if self.http_status is None or not 400 <= self.http_status <= 599:
                    raise ValueError("TTM HTTP failure requires its error status")
                if self.observed_at is None:
                    raise ValueError("TTM HTTP response requires observation time")
            elif (
                self.http_status is not None
                or self.observed_at is not None
                or self.raw_data is not None
            ):
                raise ValueError("TTM transport failure cannot invent a response")
            return self
        if any(value is not None for value in (self.failure_kind, self.retryable)):
            raise ValueError("Successful TTM requests cannot have failure diagnostics")
        if self.http_status != 200 or self.observed_at is None:
            raise ValueError("Successful TTM requests require HTTP response provenance")
        if not isinstance(self.raw_data, list):
            raise ValueError("TTM response must be a list")
        if self.status == TtmAcquisitionStatus.UNAVAILABLE:
            if self.raw_data:
                raise ValueError("Unavailable TTM coverage requires an empty response")
        elif not self.raw_data:
            raise ValueError("Successful TTM coverage requires a nonempty response")
        return self


class DurableTtmSnapshot(RawTtmSnapshot):
    """Detached Bronze identity for subject or peer evidence in one ResearchJob."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: int
    research_job_id: UUID


class RawPeerSetPayload(BaseModel):
    """An unchanged provider response with credential-safe request metadata."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderIdentity
    dataset: str
    subject_symbol: str
    request_params: dict[str, str]
    observed_at: AwareDatetime
    raw_data: JsonValue
    source_peer_set_id: int | None = None


class DurablePeerSetPayload(RawPeerSetPayload):
    """Detached evidence selected for exactly one ResearchJob."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: int
    research_job_id: UUID


class PeerExclusion(BaseModel):
    """A provider row excluded from follow-up requests, with its raw position."""

    model_config = ConfigDict(frozen=True)

    source_index: int
    symbol: str
    reason: Literal["duplicate", "subject"]


class PeerSet(BaseModel):
    """Distinct request symbols in provider order; membership is not comparability."""

    model_config = ConfigDict(frozen=True)

    subject_symbol: str
    request_symbols: tuple[str, ...]
    exclusions: tuple[PeerExclusion, ...]


class SavedPeerSet(BaseModel):
    """The selected Bronze identity, original evidence and interpreted Peer Set."""

    model_config = ConfigDict(frozen=True)

    evidence: DurablePeerSetPayload
    peer_set: PeerSet
