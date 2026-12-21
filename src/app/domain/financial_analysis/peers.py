"""Pure per-metric peer comparisons over detached, job-owned TTM facts."""

from collections.abc import Sequence
from fractions import Fraction

from app.domain.financial_analysis.peer_results import (
    PeerComparisonSet,
    PeerMetricComparison,
    PeerObservation,
)
from app.domain.standardized_facts.ttm import (
    SavedTtmFactSnapshot,
    TtmMeasure,
    TtmMeasureStatus,
    TtmMetric,
    TtmUnit,
)
from app.domain.financial_payloads import SavedPeerSet, TtmAcquisitionStatus

_MONETARY_UNITS = {TtmUnit.CURRENCY, TtmUnit.CURRENCY_PER_SHARE}
VALUATION_MULTIPLES = frozenset(
    {
        TtmMetric.ENTERPRISE_VALUE_TO_REVENUE,
        TtmMetric.ENTERPRISE_VALUE_TO_OPERATING_CASH_FLOW,
        TtmMetric.ENTERPRISE_VALUE_TO_FREE_CASH_FLOW,
        TtmMetric.ENTERPRISE_VALUE_TO_EBITDA,
    }
)


def _observation(
    symbol: str, snapshot: SavedTtmFactSnapshot | None, metric: TtmMetric
) -> PeerObservation:
    reasons = []
    item = None
    if snapshot is None:
        reasons.append("missing_snapshot")
    elif snapshot.acquisition_status != TtmAcquisitionStatus.SUCCESS:
        reasons.append(snapshot.unavailable_reason or snapshot.acquisition_status.value)
    else:
        item = next((item for item in snapshot.measures if item.metric == metric), None)
        if item is None:
            reasons.append("missing_measure")
        else:
            if item.status != TtmMeasureStatus.AVAILABLE:
                reasons.append(item.reason or item.status.value)
            if not item.comparison_eligible:
                reasons.append(item.comparison_reason or "ineligible_measure")
            if (
                metric in VALUATION_MULTIPLES
                and item.value is not None
                and item.value <= 0
            ):
                reasons.append("nonpositive_valuation_multiple")
            if not item.definition or not item.definition_source:
                reasons.append("unknown_definition")
            if item.unit in _MONETARY_UNITS and not snapshot.currency:
                reasons.append("unknown_currency")
    return PeerObservation(
        symbol=symbol,
        bronze_snapshot_id=snapshot.bronze_snapshot_id if snapshot else None,
        measure=item.model_copy(deep=True) if item else None,
        exclusion_reasons=tuple(dict.fromkeys(reasons)),
    )


def _observations(
    metric: TtmMetric,
    subject_symbol: str,
    peer_symbols: tuple[str, ...],
    selected: dict[str, SavedTtmFactSnapshot],
) -> tuple[PeerObservation, tuple[PeerObservation, ...]]:
    subject = _observation(subject_symbol, selected.get(subject_symbol), metric)
    peers = tuple(
        _observation(symbol, selected.get(symbol), metric) for symbol in peer_symbols
    )
    return subject, peers


def _comparable_basis(subject: PeerObservation) -> TtmMeasure | None:
    """Return the subject measure when its metadata can anchor compatibility."""
    basis = subject.measure
    if basis is None or not basis.definition or not basis.definition_source:
        return None
    if basis.unit is None:
        return None
    return basis


def _eligible_peers(peers: tuple[PeerObservation, ...]) -> list[PeerObservation]:
    return [peer for peer in peers if not peer.exclusion_reasons]


def _reference_measure(
    basis: TtmMeasure | None, peers: tuple[PeerObservation, ...]
) -> TtmMeasure | None:
    """Prefer the subject basis, then the first eligible peer, then any peer."""
    if basis is not None:
        return basis
    for candidates in (_eligible_peers(peers), peers):
        measure = next(
            (peer.measure for peer in candidates if peer.measure is not None), None
        )
        if measure is not None:
            return measure
    return None


def _comparison_currency(
    reference: TtmMeasure | None,
    subject_symbol: str,
    peers: tuple[PeerObservation, ...],
    selected: dict[str, SavedTtmFactSnapshot],
) -> str | None:
    """Use the subject's currency, else the eligible peers' single shared currency."""
    if reference is None or reference.unit not in _MONETARY_UNITS:
        return None
    subject_snapshot = selected.get(subject_symbol)
    currency = subject_snapshot.currency if subject_snapshot else None
    if currency:
        return currency
    currencies = {selected[peer.symbol].currency for peer in _eligible_peers(peers)}
    if len(currencies) == 1:
        return currencies.pop()
    return currency


def _peer_ambiguity(
    basis: TtmMeasure | None,
    peers: tuple[PeerObservation, ...],
    selected: dict[str, SavedTtmFactSnapshot],
) -> tuple[str, ...]:
    """Without a subject basis, eligible peers must agree on their metadata."""
    if basis is not None:
        return ()
    candidates = _eligible_peers(peers)
    measures = [peer.measure for peer in candidates if peer.measure is not None]
    reasons = []
    if len({item.unit for item in measures}) > 1:
        reasons.append("ambiguous_peer_units")
    if len({(item.definition, item.definition_source) for item in measures}) > 1:
        reasons.append("ambiguous_peer_definition")
    if len({selected[peer.symbol].catalog_version for peer in candidates}) > 1:
        reasons.append("ambiguous_peer_catalog_version")
    return tuple(reasons)


def _anchor_catalog_version(
    basis: TtmMeasure | None,
    subject_symbol: str,
    selected: dict[str, SavedTtmFactSnapshot],
) -> str | None:
    """Return the subject's catalog version when the subject anchors compatibility."""
    subject_snapshot = selected.get(subject_symbol)
    if basis is None or subject_snapshot is None:
        return None
    return subject_snapshot.catalog_version


def _checked_peer(
    peer: PeerObservation,
    reference: TtmMeasure | None,
    *,
    ambiguity: tuple[str, ...],
    anchor_catalog_version: str | None,
    currency: str | None,
    selected: dict[str, SavedTtmFactSnapshot],
) -> PeerObservation:
    reasons = [*peer.exclusion_reasons, *ambiguity]
    item = peer.measure
    if item is not None and reference is not None:
        if item.unit != reference.unit:
            reasons.append("incompatible_units")
        if (item.definition, item.definition_source) != (
            reference.definition,
            reference.definition_source,
        ):
            reasons.append("incompatible_definition")
        peer_snapshot = selected[peer.symbol]
        if (
            anchor_catalog_version is not None
            and peer_snapshot.catalog_version != anchor_catalog_version
        ):
            reasons.append("incompatible_catalog_version")
        if reference.unit in _MONETARY_UNITS:
            if currency is None:
                reasons.append("ambiguous_peer_currency")
            elif peer_snapshot.currency and peer_snapshot.currency != currency:
                reasons.append("incompatible_currency")
    return peer.model_copy(update={"exclusion_reasons": tuple(dict.fromkeys(reasons))})


def _peer_median(
    peers: tuple[PeerObservation, ...],
) -> tuple[int | float | None, tuple[str, ...]]:
    """Return the unweighted median of included values and any reason it is absent."""
    values = sorted(
        peer.measure.value
        for peer in peers
        if not peer.exclusion_reasons
        and peer.measure is not None
        and peer.measure.value is not None
    )
    if len(values) < 3:
        return None, ("fewer_than_three_valid_peers",)
    middle = len(values) // 2
    if len(values) % 2 == 1:
        return values[middle], ()
    midpoint = (Fraction(values[middle - 1]) + Fraction(values[middle])) / 2
    if midpoint.denominator == 1:
        return midpoint.numerator, ()
    try:
        return float(midpoint), ()
    except OverflowError:
        return None, ("nonfinite_median",)


def _limitations(unit: TtmUnit | None) -> tuple[str, ...]:
    limitations = [
        "peer_membership_does_not_establish_economic_comparability",
        "no_universal_quality_ranking",
    ]
    if unit == TtmUnit.CURRENCY:
        limitations.append("monetary_totals_depend_on_company_size")
    elif unit == TtmUnit.CURRENCY_PER_SHARE:
        limitations.append("per_share_values_depend_on_share_denomination")
    return tuple(limitations)


def _compare_metric(
    metric: TtmMetric,
    subject_symbol: str,
    peer_symbols: tuple[str, ...],
    selected: dict[str, SavedTtmFactSnapshot],
) -> PeerMetricComparison:
    subject, peers = _observations(metric, subject_symbol, peer_symbols, selected)
    basis = _comparable_basis(subject)
    reference = _reference_measure(basis, peers)
    currency = _comparison_currency(reference, subject_symbol, peers, selected)
    ambiguity = _peer_ambiguity(basis, peers, selected)
    anchor_catalog_version = _anchor_catalog_version(basis, subject_symbol, selected)
    checked = tuple(
        _checked_peer(
            peer,
            reference,
            ambiguity=ambiguity,
            anchor_catalog_version=anchor_catalog_version,
            currency=currency,
            selected=selected,
        )
        for peer in peers
    )
    median, median_reasons = _peer_median(checked)
    unit = reference.unit if reference else None
    included = tuple(peer.symbol for peer in checked if not peer.exclusion_reasons)
    return PeerMetricComparison(
        metric=metric,
        unit=unit,
        currency=currency,
        definition=reference.definition if reference else None,
        subject=subject.model_copy(
            update={
                "exclusion_reasons": (*subject.exclusion_reasons, "subject_company")
            }
        ),
        peers=checked,
        included_symbols=included,
        excluded_symbols=tuple(
            peer.symbol for peer in checked if peer.exclusion_reasons
        ),
        valid_count=len(included),
        median=median,
        exclusion_reasons=median_reasons,
        limitations=_limitations(unit),
    )


def compare_peer_ttm(
    peer_set: SavedPeerSet, snapshots: Sequence[SavedTtmFactSnapshot]
) -> PeerComparisonSet:
    """Compare every supported measure using distinct saved peers, never the subject.

    Each median needs three eligible observations. All source values, acquisition
    gaps and unsupported fields remain in copied snapshots. This function performs
    no I/O and does not infer a target price or a universal quality ranking.

    Args:
        peer_set: Detached saved membership and its original Bronze evidence.
        snapshots: At most one selected snapshot per company in the same job.

    Returns:
        Every supported metric in canonical order, retaining peer request order.
        Subject metadata anchors compatibility when known; otherwise the eligible
        peers must have unambiguous definitions, catalog versions and units.
        Monetary comparisons additionally require compatible known currency.

    Raises:
        ValueError: Membership is malformed, snapshots are unowned or outside the
            Peer Set, or selected snapshots or metric identities are duplicated.
    """
    subject = peer_set.peer_set.subject_symbol.strip().upper()
    if not subject or any(
        not symbol.strip() for symbol in peer_set.peer_set.request_symbols
    ):
        raise ValueError("Peer symbols must be nonempty")
    if subject != peer_set.evidence.subject_symbol.strip().upper():
        raise ValueError("Saved Peer Set subject must match its evidence")
    symbols = tuple(
        dict.fromkeys(
            symbol.strip().upper()
            for symbol in peer_set.peer_set.request_symbols
            if symbol.strip().upper() != subject
        )
    )
    selected = {}
    for snapshot in snapshots:
        if snapshot.research_job_id != peer_set.evidence.research_job_id:
            raise ValueError(
                "Peer snapshots must belong to the saved Peer Set's ResearchJob"
            )
        symbol = snapshot.symbol.strip().upper()
        if symbol not in {subject, *symbols}:
            raise ValueError(
                f"Snapshot company is outside the saved Peer Set: {symbol}"
            )
        if symbol in selected:
            raise ValueError(f"Duplicate selected TTM snapshot: {symbol}")
        metrics = [item.metric for item in snapshot.measures if item.metric is not None]
        if len(metrics) != len(set(metrics)):
            raise ValueError(f"Duplicate selected TTM metric: {symbol}")
        selected[symbol] = snapshot
    return PeerComparisonSet(
        peer_set=peer_set.model_copy(deep=True),
        snapshots=tuple(snapshot.model_copy(deep=True) for snapshot in snapshots),
        metrics=tuple(
            _compare_metric(metric, subject, symbols, selected) for metric in TtmMetric
        ),
    )
