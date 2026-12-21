"""Detached per-metric peer evidence and versioned descriptive medians."""

from pydantic import Field

from app.domain.standardized_facts.drafts import StandardizedFactDraft
from app.domain.standardized_facts.ttm import (
    SavedTtmFactSnapshot,
    TtmMeasure,
    TtmMetric,
    TtmUnit,
)
from app.domain.financial_payloads import SavedPeerSet


class PeerObservation(StandardizedFactDraft):
    """One scalar and its Bronze reference, or an explicit acquisition/metric gap."""

    symbol: str
    bronze_snapshot_id: int | None
    measure: TtmMeasure | None
    exclusion_reasons: tuple[str, ...]


class PeerMetricComparison(StandardizedFactDraft):
    """A descriptive median; eligibility does not establish economic comparability."""

    metric: TtmMetric
    formula_id: str = "peer.unweighted_median.v1"
    unit: TtmUnit | None
    currency: str | None
    definition: str | None
    subject: PeerObservation
    peers: tuple[PeerObservation, ...]
    included_symbols: tuple[str, ...]
    excluded_symbols: tuple[str, ...]
    valid_count: int = Field(ge=0)
    median: int | float | None
    exclusion_reasons: tuple[str, ...]
    limitations: tuple[str, ...]


class PeerComparisonSet(StandardizedFactDraft):
    """Saved membership, original detached snapshots and all supported measures."""

    peer_set: SavedPeerSet
    snapshots: tuple[SavedTtmFactSnapshot, ...]
    metrics: tuple[PeerMetricComparison, ...]
