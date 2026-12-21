"""Explicit FMP statement request identity and metadata-based history selection."""

from collections.abc import Sequence
from datetime import date, datetime, timezone
from uuid import UUID

from app.domain.standardized_facts import FinancialFactDraft
from app.external_apis.adapters.fmp.catalog import (
    FMP_FINANCIAL_KIND_BY_DATASET,
    FMP_STATEMENT_DATASETS,
    FMPDataset,
)
from app.external_apis.adapters.fmp.financial import (
    _financial_payload_error,
    _interpret_financial_payload,
)
from app.external_apis.adapters.fmp.validation import (
    request_limit,
    validate_fmp_payload_set_identity,
)
from app.domain.financial_payloads import DurableProviderPayload, ProviderPayloadDomain


def interpret_fmp_statement_history(
    payloads: Sequence[DurableProviderPayload],
    *,
    annual_observations: int = 5,
) -> list[FinancialFactDraft]:
    """Select annual observations, newer quarters and their prior-year counterparts.

    Each of the three statements must have one explicit annual request and one
    quarterly request. Empty successful responses represent unavailable history.
    Duplicate fiscal periods use the latest filing date, then period end, with
    the first source position breaking exact ties. Source indexes stay original.
    """
    return _interpret_statement_history(
        payloads, annual_observations=annual_observations, require_all_requests=True
    )


def interpret_fmp_memo_statements(
    payloads: Sequence[DurableProviderPayload],
    *,
    annual_observations: int = 5,
) -> list[FinancialFactDraft]:
    """Select available statement responses; batch validation owns memo readiness.

    A response for the other cadence is not required. Legacy key metrics are
    optional and are not interpreted for memo preparation.
    """
    statements = [
        payload for payload in payloads if payload.dataset != FMPDataset.KEY_METRICS
    ]
    return _interpret_statement_history(
        statements, annual_observations=annual_observations, require_all_requests=False
    )


def _interpret_statement_history(
    payloads: Sequence[DurableProviderPayload],
    *,
    annual_observations: int,
    require_all_requests: bool,
) -> list[FinancialFactDraft]:
    if (
        isinstance(annual_observations, bool)
        or not isinstance(annual_observations, int)
        or annual_observations < 1
    ):
        raise ValueError("Annual observations must be a positive integer")
    symbol = _requested_symbol(payloads, require_all_requests=require_all_requests)
    research_job_id = payloads[0].research_job_id
    drafts = [
        draft
        for payload in payloads
        for draft in _request_checked_drafts(payload, symbol, research_job_id)
    ]
    latest = _latest_per_period(drafts)
    return _selected_history(
        latest,
        annual_observations=annual_observations,
        require_all_requests=require_all_requests,
    )


def _requested_symbol(
    payloads: Sequence[DurableProviderPayload],
    *,
    require_all_requests: bool,
) -> str:
    """Validate each cadence's request set and return their shared symbol.

    Strict history requires every statement for both cadences. Memo statements
    validate only the cadences and statements that were requested.
    """
    if not payloads:
        raise _financial_payload_error(None, "Missing required statement payloads")
    group_symbols: list[tuple[DurableProviderPayload, str]] = []
    for group in _payloads_by_period(payloads).values():
        if not group and not require_all_requests:
            continue
        expected_datasets = (
            FMP_STATEMENT_DATASETS
            if require_all_requests
            else tuple(
                dataset
                for dataset in FMP_STATEMENT_DATASETS
                if any(payload.dataset == dataset for payload in group)
            )
        )
        _, group_symbol = validate_fmp_payload_set_identity(
            group,
            domain=ProviderPayloadDomain.FINANCIAL,
            expected_datasets=expected_datasets,
            scope_field="symbol",
        )
        group_symbols.append((group[0], group_symbol))
    requested_symbol = group_symbols[0][1]
    for first_in_group, group_symbol in group_symbols[1:]:
        if group_symbol != requested_symbol:
            raise _financial_payload_error(
                first_in_group, "Statement payloads have different requested symbols"
            )
    return requested_symbol


def _payloads_by_period(
    payloads: Sequence[DurableProviderPayload],
) -> dict[str, list[DurableProviderPayload]]:
    """Group payloads by their explicit annual or quarterly request period."""
    groups: dict[str, list[DurableProviderPayload]] = {"annual": [], "quarter": []}
    for payload in payloads:
        period = payload.request_params.get("period")
        if not isinstance(period, str) or period not in groups:
            raise _financial_payload_error(
                payload, "Missing explicit statement request period"
            )
        groups[period].append(payload)
    return groups


def _request_checked_drafts(
    payload: DurableProviderPayload,
    requested_symbol: str,
    research_job_id: UUID,
) -> list[FinancialFactDraft]:
    """Check one payload's request identity, then interpret its rows."""
    if payload.research_job_id != research_job_id:
        raise _financial_payload_error(
            payload, "Statement payloads belong to different ResearchJobs"
        )
    if payload.symbol is None or payload.symbol.strip().upper() != requested_symbol:
        raise _financial_payload_error(
            payload, "Statement payloads have different requested symbols"
        )
    symbol = payload.request_params.get("symbol")
    if (
        not isinstance(symbol, str)
        or symbol.strip().upper() != payload.symbol.strip().upper()
    ):
        raise _financial_payload_error(
            payload, "Statement request symbol does not match payload symbol"
        )
    _check_request_coverage(payload)
    if payload.raw_data == []:
        return []
    expected_periods = (
        {"FY"}
        if payload.request_params["period"] == "annual"
        else {"Q1", "Q2", "Q3", "Q4"}
    )
    drafts: list[FinancialFactDraft] = []
    for draft in _interpret_financial_payload(payload):
        period = draft.period.upper()
        if period not in expected_periods:
            raise _financial_payload_error(
                payload, "Financial period does not match statement request period"
            )
        drafts.append(draft.model_copy(update={"period": period}))
    return drafts


def _check_request_coverage(payload: DurableProviderPayload) -> None:
    """Require an explicit positive request limit."""
    try:
        limit = request_limit(payload.request_params.get("limit"))
    except ValueError as exc:
        raise _financial_payload_error(
            payload, "Malformed statement request coverage"
        ) from exc
    if limit is None:
        raise _financial_payload_error(
            payload, "Missing explicit statement request coverage"
        )
    if limit < 1:
        raise _financial_payload_error(payload, "Malformed statement request coverage")


def _latest_per_period(
    drafts: Sequence[FinancialFactDraft],
) -> list[FinancialFactDraft]:
    """Keep one draft per statement and fiscal period, ranked by _report_order.

    Exact ties keep the draft with the first source position.
    """
    latest: dict[tuple[str, int, str], FinancialFactDraft] = {}
    for draft in drafts:
        key = (draft.kind, draft.fiscal_year, draft.period)
        existing = latest.get(key)
        if existing is None or _report_order(draft) > _report_order(existing):
            latest[key] = draft
    return list(latest.values())


def _selected_history(
    drafts: Sequence[FinancialFactDraft],
    *,
    annual_observations: int,
    require_all_requests: bool,
) -> list[FinancialFactDraft]:
    """Select annual history, then the quarters after the annual baseline."""
    annuals = [draft for draft in drafts if draft.period == "FY"]
    quarters = [draft for draft in drafts if draft.period != "FY"]
    if require_all_requests:
        baseline = (
            max(annuals, key=lambda draft: draft.fiscal_period_end) if annuals else None
        )
    else:
        baseline = _matching_annual_baseline(annuals)
    selected = [
        *_annual_history(
            annuals,
            annual_observations=annual_observations,
            kept_baseline=None if require_all_requests else baseline,
        ),
        *_interim_quarters(quarters, baseline),
    ]
    return sorted(
        selected, key=lambda draft: (draft.kind, draft.fiscal_period_end, draft.period)
    )


def _annual_history(
    annuals: Sequence[FinancialFactDraft],
    *,
    annual_observations: int,
    kept_baseline: FinancialFactDraft | None,
) -> list[FinancialFactDraft]:
    """Select each statement's latest annuals, keeping any memo baseline period."""
    selected: list[FinancialFactDraft] = []
    for kind in {draft.kind for draft in annuals}:
        available = sorted(
            (draft for draft in annuals if draft.kind == kind),
            key=lambda draft: draft.fiscal_period_end,
            reverse=True,
        )
        history = available[:annual_observations]
        if kept_baseline is not None:
            matching = next(
                draft
                for draft in available
                if draft.fiscal_year == kept_baseline.fiscal_year
                and draft.fiscal_period_end.date()
                == kept_baseline.fiscal_period_end.date()
            )
            if matching not in history:
                # Keep the readiness baseline even behind newer partial annuals.
                history = [*history[:-1], matching]
        selected.extend(history)
    return selected


def _interim_quarters(
    quarters: Sequence[FinancialFactDraft],
    baseline: FinancialFactDraft | None,
) -> list[FinancialFactDraft]:
    """Select quarters after the baseline and their prior-year comparisons.

    Without a baseline, every quarter is selected.
    """
    if baseline is None:
        return list(quarters)
    interim = {
        (draft.fiscal_year, draft.period)
        for draft in quarters
        if draft.fiscal_period_end > baseline.fiscal_period_end
    }
    comparisons = {(year - 1, period) for year, period in interim}
    return [
        draft
        for draft in quarters
        if (draft.fiscal_year, draft.period) in interim | comparisons
    ]


def _matching_annual_baseline(
    annuals: Sequence[FinancialFactDraft],
) -> FinancialFactDraft | None:
    """Find the latest fiscal period shared by all three statement types."""
    periods: dict[tuple[int, date], list[FinancialFactDraft]] = {}
    required_kinds = {
        FMP_FINANCIAL_KIND_BY_DATASET[dataset] for dataset in FMP_STATEMENT_DATASETS
    }
    for draft in annuals:
        periods.setdefault(
            (draft.fiscal_year, draft.fiscal_period_end.date()), []
        ).append(draft)
    complete = [
        group[0]
        for group in periods.values()
        if {draft.kind for draft in group} == required_kinds
    ]
    return (
        max(complete, key=lambda draft: draft.fiscal_period_end) if complete else None
    )


def _report_order(draft: FinancialFactDraft) -> tuple[datetime, datetime]:
    """Rank duplicate periods by provider metadata instead of response order."""
    return (
        draft.filing_date or datetime.min.replace(tzinfo=timezone.utc),
        draft.fiscal_period_end,
    )
