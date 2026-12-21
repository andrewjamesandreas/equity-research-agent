"""Provider-owned memo request identity and reporting-period summaries."""

from datetime import datetime, timezone
from typing import assert_never

from app.external_apis.adapters.fmp.acquisition import AcquisitionScope, FMPAcquisition
from app.external_apis.adapters.fmp.catalog import FMPDataset
from app.domain.financial_acquisitions import (
    FinancialAcquisitionPolicy,
    RawFinancialAcquisition,
    RawPeerSetAcquisition,
    RawQuoteAcquisition,
    RawStatementsAcquisition,
    RawTtmAcquisition,
)
from app.domain.financial_payloads import (
    ProviderIdentity,
    RawProviderPayload,
    TtmAcquisitionStatus,
)


def can_reuse_memo(
    scope: AcquisitionScope,
    evidence: RawFinancialAcquisition,
    policy: FinancialAcquisitionPolicy,
) -> bool:
    """Reject incompatible or implicit request policies before reuse."""
    match evidence:
        case RawStatementsAcquisition(payloads=payloads):
            return FMPAcquisition.can_reuse_statement_history(
                scope,
                payloads,
                annual_observations=policy.annual_observations,
                quarterly_limit=policy.quarterly_request_limit,
            )
        case RawQuoteAcquisition(payload=quote):
            return (
                quote.provider == ProviderIdentity.FMP
                and quote.domain == "market"
                and quote.dataset == FMPDataset.QUOTE
                and quote.symbol == scope.symbol
                and quote.country is None
                and quote.request_params == {"symbol": scope.symbol}
            )
        case RawPeerSetAcquisition(peer_set=peer_set):
            return (
                peer_set is not None
                and peer_set.provider == ProviderIdentity.FMP
                and peer_set.dataset == FMPDataset.STOCK_PEERS
                and peer_set.subject_symbol == scope.symbol
                and peer_set.request_params == {"symbol": scope.symbol}
            )
        case RawTtmAcquisition(ttm=ttm):
            return (
                ttm.provider == ProviderIdentity.FMP
                and ttm.dataset == FMPDataset.KEY_METRICS_TTM
                and ttm.symbol == scope.symbol
                and ttm.request_params == {"symbol": scope.symbol}
                and ttm.status != TtmAcquisitionStatus.REQUEST_FAILED
            )
        case _:
            assert_never(evidence)


def _provider_payloads(
    evidence: RawFinancialAcquisition,
) -> tuple[RawProviderPayload, ...]:
    match evidence:
        case RawStatementsAcquisition(payloads=payloads):
            return payloads
        case RawQuoteAcquisition(payload=payload):
            return (payload,)
        case RawPeerSetAcquisition() | RawTtmAcquisition():
            return ()
        case _:
            assert_never(evidence)


def reporting_periods(evidence: RawFinancialAcquisition) -> tuple[str, ...]:
    """Report only explicit statement periods, never a response observation date."""
    periods = set()
    for payload in _provider_payloads(evidence):
        if payload.domain != "financial" or not isinstance(payload.raw_data, list):
            continue
        for row in payload.raw_data:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("date"), str):
                periods.add(
                    f"{payload.dataset}:{row['date']}:{row.get('fiscalYear', '')}:{row.get('period', '')}"
                )
    return tuple(sorted(periods))


def latest_filing_at(evidence: RawFinancialAcquisition) -> datetime | None:
    """Retain only explicit source filing metadata; a check cannot invent it."""
    timestamps = []
    for payload in _provider_payloads(evidence):
        if payload.domain != "financial" or not isinstance(payload.raw_data, list):
            continue
        for row in payload.raw_data:
            if not isinstance(row, dict):
                continue
            for key in ("acceptedDate", "filingDate", "fillingDate"):
                value = row.get(key)
                if not isinstance(value, str):
                    continue
                try:
                    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                # FMP's date-only filings have day precision; never round up.
                if timestamp.tzinfo is None:
                    if len(value) != 10:
                        continue
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                timestamps.append(timestamp)
                break
    return max(timestamps, default=None)
