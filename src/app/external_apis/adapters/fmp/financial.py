"""Financial interpretation for FMP Provider Payloads."""

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from app.external_apis.adapters.errors import provider_payload_error
from app.external_apis.adapters.fmp.catalog import (
    FMP_FINANCIAL_KIND_BY_DATASET,
    FMP_FINANCIAL_SOURCE_MAP,
    FMPDataset,
)
from app.external_apis.adapters.fmp.validation import utc_date
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts import (
    FinancialFactDraft,
    FinancialFactKind,
    FinancialPeriodBasis,
    StandardMetric,
)
from app.domain.standardized_facts import ProviderPayloadInterpretationError


_SHARE_COUNT_METRICS = frozenset(
    {
        StandardMetric.SHARES_OUTSTANDING,
        StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES,
    }
)


def _financial_payload_error(
    payload: DurableProviderPayload | None,
    reason: str,
) -> ProviderPayloadInterpretationError:
    """Build a financial interpretation error with Provider Payload lineage."""

    return provider_payload_error(
        payload=payload,
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.FINANCIAL,
        dataset=None,
        reason=reason,
    )


def _classify_financial_payload(
    payload: DurableProviderPayload,
) -> FinancialFactKind:
    """Return the Silver fact kind for one validated FMP dataset."""

    try:
        return FMP_FINANCIAL_KIND_BY_DATASET[FMPDataset(payload.dataset)]
    except (KeyError, ValueError) as error:
        raise _financial_payload_error(
            payload,
            "Unsupported FMP financial dataset",
        ) from error


def _interpret_financial_payload(
    payload: DurableProviderPayload,
) -> list[FinancialFactDraft]:
    """Interpret one validated FMP financial dataset into neutral drafts."""

    kind = _classify_financial_payload(payload)
    requested_symbol = payload.symbol
    if not isinstance(requested_symbol, str) or not requested_symbol.strip():
        raise _financial_payload_error(payload, "Missing requested financial symbol")
    if not isinstance(payload.raw_data, list) or not payload.raw_data:
        raise _financial_payload_error(
            payload,
            "Expected a non-empty list-shaped financial response",
        )

    return [
        _financial_draft(
            payload,
            kind,
            requested_symbol=requested_symbol.strip().upper(),
            source_index=source_index,
            item=item,
        )
        for source_index, item in enumerate(payload.raw_data)
    ]


@dataclass(frozen=True)
class _LineItems:
    """Standardized metrics read from one FMP financial row."""

    values: dict[str, int | float]
    units: dict[str, str]
    source_keys: dict[str, str]


def _financial_draft(
    payload: DurableProviderPayload,
    kind: FinancialFactKind,
    *,
    requested_symbol: str,
    source_index: int,
    item: object,
) -> FinancialFactDraft:
    """Build one neutral draft from one FMP financial row."""

    if not isinstance(item, dict):
        raise _financial_payload_error(
            payload,
            f"Expected a financial record object at source_index={source_index}",
        )

    symbol = _row_symbol(payload, item, requested_symbol)
    period = _row_period(payload, item)
    fiscal_year = _fiscal_year(payload, item)
    fiscal_period_end = _required_date(payload, item, "date", "fiscal period end")
    filing_date = _required_date(payload, item, "filingDate", "filing")
    line_items = _line_items(payload, item)
    currency = _reported_currency(payload, item)
    duration_start, duration_end = _duration(payload, kind, item, fiscal_period_end)

    used_source_keys = set(FMP_FINANCIAL_SOURCE_MAP) & item.keys()
    return FinancialFactDraft(
        kind=kind,
        symbol=symbol,
        period=period,
        fiscal_year=fiscal_year,
        fiscal_period_end=fiscal_period_end,
        filing_date=filing_date,
        currency=currency,
        period_basis=_period_basis(kind, period),
        duration_start=duration_start,
        duration_end=duration_end,
        source_observed_at=payload.observed_at,
        metric_units=line_items.units,
        key_line_items=line_items.values,
        ancillary_line_items={
            key: value for key, value in item.items() if key not in used_source_keys
        },
        mapping_metadata={
            "_source": _source_metadata(payload, source_index),
            **line_items.source_keys,
            **_capital_expenditure_convention(line_items),
        },
    )


def _row_symbol(
    payload: DurableProviderPayload,
    item: dict[str, Any],
    requested_symbol: str,
) -> str:
    """Return the row's normalized symbol, which must match the request."""

    symbol = item.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise _financial_payload_error(payload, "Missing required financial symbol")
    normalized_symbol = symbol.strip().upper()
    if normalized_symbol != requested_symbol:
        raise _financial_payload_error(
            payload,
            "Financial row does not match requested symbol",
        )
    return normalized_symbol


def _row_period(payload: DurableProviderPayload, item: dict[str, Any]) -> str:
    """Return the row's stripped fiscal period label."""

    period = item.get("period")
    if not isinstance(period, str) or not period.strip():
        raise _financial_payload_error(payload, "Missing required financial period")
    return period.strip()


def _fiscal_year(payload: DurableProviderPayload, item: dict[str, Any]) -> int:
    """Return the row's fiscal year from an integer or digit string."""

    source = item.get("fiscalYear")
    if isinstance(source, int) and not isinstance(source, bool):
        return source
    if isinstance(source, str) and source.isdigit():
        return int(source)
    raise _financial_payload_error(
        payload,
        "Missing or malformed required financial fiscal year",
    )


def _required_date(
    payload: DurableProviderPayload,
    item: dict[str, Any],
    key: str,
    label: str,
) -> datetime:
    """Return a required YYYY-MM-DD row date as UTC midnight."""

    value = utc_date(item.get(key))
    if value is None:
        raise _financial_payload_error(
            payload,
            f"Missing or malformed required financial {label} date",
        )
    return value


def _line_items(payload: DurableProviderPayload, item: dict[str, Any]) -> _LineItems:
    """Read the row's standardized metrics, their units and source keys."""

    line_items = _LineItems(values={}, units={}, source_keys={})
    for source_key, metric in FMP_FINANCIAL_SOURCE_MAP.items():
        if source_key not in item:
            continue
        value = item[source_key]
        if metric is StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES and value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise _financial_payload_error(
                payload,
                f"Financial metric {source_key} must be a finite number",
            )
        line_items.values[metric.value] = value
        line_items.units[metric.value] = (
            "shares" if metric in _SHARE_COUNT_METRICS else "currency"
        )
        line_items.source_keys[metric.value] = source_key
    return line_items


def _source_metadata(
    payload: DurableProviderPayload,
    source_index: int,
) -> dict[str, Any]:
    """Return the Provider Payload lineage recorded for one row."""

    source: dict[str, Any] = {
        "provider_payload_id": payload.id,
        "provider": str(payload.provider),
        "dataset": str(payload.dataset),
        "source_index": source_index,
    }
    if payload.source_provider_payload_id is not None:
        source["source_provider_payload_id"] = payload.source_provider_payload_id
    return source


def _capital_expenditure_convention(line_items: _LineItems) -> dict[str, str]:
    """Return the capital expenditure sign convention when the row reports it."""

    if StandardMetric.CAPITAL_EXPENDITURE not in line_items.values:
        return {}
    # FMP's endpoint example uses signed cash effects, with spending
    # negative. Preserve the source value and expose its convention in
    # provider-neutral metadata rather than making analysis infer it.
    return {
        "capital_expenditure_sign": "outflow_negative",
        "capital_expenditure_definition_source": (
            "https://site.financialmodelingprep.com/developer/docs/stable/"
            "cashflow-statement"
        ),
    }


def _reported_currency(
    payload: DurableProviderPayload,
    item: dict[str, Any],
) -> str | None:
    """Return the row's stripped reported currency, when present."""

    currency = item.get("reportedCurrency")
    if currency is None:
        return None
    if not isinstance(currency, str) or not currency.strip():
        raise _financial_payload_error(payload, "Malformed reported currency")
    return currency.strip()


def _period_basis(
    kind: FinancialFactKind,
    period: str,
) -> FinancialPeriodBasis | None:
    """Return the basis a statement kind or annual label establishes."""

    if kind is FinancialFactKind.BALANCE_SHEET:
        return FinancialPeriodBasis.POINT_IN_TIME
    if period.upper() == "FY":
        return FinancialPeriodBasis.ANNUAL
    return None


def _duration(
    payload: DurableProviderPayload,
    kind: FinancialFactKind,
    item: dict[str, Any],
    fiscal_period_end: datetime,
) -> tuple[datetime | None, datetime | None]:
    """Return an explicit source flow interval, or no interval."""

    # A quarter label does not establish discrete versus cumulative flows.
    # Retain an explicit source interval without inventing its start date.
    start_date = item.get("startDate")
    if start_date is None:
        return None, None
    duration_start = utc_date(start_date)
    if kind is FinancialFactKind.BALANCE_SHEET or duration_start is None:
        raise _financial_payload_error(payload, "Malformed financial duration")
    if duration_start > fiscal_period_end:
        raise _financial_payload_error(payload, "Financial duration is reversed")
    return duration_start, fiscal_period_end
