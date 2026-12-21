"""Optional Key Metrics TTM acquisition and durable evidence interpretation."""

import asyncio
import json
import math
from datetime import datetime, timezone

from httpx import AsyncClient, RequestError, Response
from pydantic import JsonValue

from app.external_apis.adapters.fmp.acquisition import (
    _FMP_API_BASE_URL,
    fmp_request_headers,
)
from app.external_apis.adapters.fmp.availability import is_provider_transport_error
from app.external_apis.adapters.fmp.catalog import (
    FMPDataset,
    FMP_ENDPOINT_PATH_BY_DATASET,
)
from app.external_apis.adapters.request_budget import ProviderRequestBudget
from app.domain.financial_payloads import (
    DurableTtmSnapshot,
    ProviderIdentity,
    RawTtmSnapshot,
    TtmAcquisitionStatus,
    TtmRequestFailureKind,
)
from app.domain.standardized_facts.ttm import (
    TtmFactSnapshotDraft,
    TtmMeasure,
    TtmMeasureStatus,
    TtmUnit,
)
from app.external_apis.adapters.fmp.ttm_catalog import CATALOG_VERSION, TTM_FIELDS

_URL = f"{_FMP_API_BASE_URL}/{FMP_ENDPOINT_PATH_BY_DATASET[FMPDataset.KEY_METRICS_TTM]}"
_MAX_ATTEMPTS = 3


def interpret_ttm(payload: DurableTtmSnapshot) -> tuple[TtmFactSnapshotDraft, ...]:
    """Interpret every documented field and expose unknown fields as unsupported."""
    payload = DurableTtmSnapshot.model_validate(payload)
    if (
        payload.provider != ProviderIdentity.FMP
        or payload.dataset != FMPDataset.KEY_METRICS_TTM
    ):
        raise ValueError(
            "FMP TTM interpretation requires matching provider and dataset"
        )
    if payload.status != TtmAcquisitionStatus.SUCCESS:
        return (
            _snapshot(
                payload,
                source_row_index=-1,
                measures=(),
                unavailable_reason=(
                    "coverage_unavailable"
                    if payload.status == TtmAcquisitionStatus.UNAVAILABLE
                    else "request_failed"
                ),
            ),
        )
    rows = validate_ttm_response(payload.symbol, payload.raw_data)
    snapshots = []
    for index, row in enumerate(rows):
        currency = row.get("reportedCurrency")
        currency = (
            currency.strip().upper()
            if isinstance(currency, str) and currency.strip()
            else None
        )
        measures = tuple(
            _interpret_measure(field, row.get(field), currency) for field in TTM_FIELDS
        )
        unsupported = tuple(
            TtmMeasure(
                metric=None,
                source_field=field,
                unit=None,
                value=None,
                status=TtmMeasureStatus.UNSUPPORTED,
                reason="unsupported_field",
                definition=None,
                definition_source=None,
                eligibility_rule=None,
                comparison_direction=None,
                comparison_eligible=False,
                comparison_reason="unsupported_field",
            )
            for field in row
            if field not in TTM_FIELDS and field not in {"symbol", "reportedCurrency"}
        )
        snapshots.append(
            _snapshot(
                payload,
                source_row_index=index,
                currency=currency,
                measures=measures + unsupported,
            )
        )
    return tuple(snapshots)


def _snapshot(
    payload: DurableTtmSnapshot,
    *,
    source_row_index: int,
    measures: tuple[TtmMeasure, ...],
    currency: str | None = None,
    unavailable_reason: str | None = None,
) -> TtmFactSnapshotDraft:
    return TtmFactSnapshotDraft(
        bronze_snapshot_id=payload.id,
        provider=payload.provider,
        dataset=payload.dataset,
        symbol=payload.symbol,
        catalog_version=CATALOG_VERSION,
        source_observed_at=payload.observed_at,
        acquisition_status=payload.status,
        source_row_index=source_row_index,
        currency=currency,
        measures=measures,
        unavailable_reason=unavailable_reason,
    )


def _interpret_measure(
    field: str, value: JsonValue, currency: str | None
) -> TtmMeasure:
    definition = TTM_FIELDS[field]
    reason = None
    numeric_value: int | float | None = None
    if value is None:
        reason = "missing_value"
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        reason = "not_numeric"
    elif isinstance(value, float) and not math.isfinite(value):
        reason = "nonfinite_value"
    else:
        numeric_value = value
    comparison_reason = reason
    status = TtmMeasureStatus.AVAILABLE
    if value is None:
        status = TtmMeasureStatus.MISSING
    elif reason is not None:
        status = TtmMeasureStatus.INVALID
    if reason is None:
        if (
            definition.eligibility_rule == "positive_finite_same_definition"
            and numeric_value is not None
            and numeric_value <= 0
        ):
            comparison_reason = "nonpositive_valuation_multiple"
        elif (
            definition.unit in {TtmUnit.CURRENCY, TtmUnit.CURRENCY_PER_SHARE}
            and currency is None
        ):
            comparison_reason = "unknown_currency"
    return TtmMeasure(
        metric=definition.metric,
        source_field=field,
        unit=definition.unit,
        value=numeric_value,
        status=status,
        reason=reason,
        definition=definition.definition,
        definition_source=definition.definition_source,
        eligibility_rule=definition.eligibility_rule,
        comparison_direction=definition.comparison_direction,
        comparison_eligible=comparison_reason is None,
        comparison_reason=comparison_reason,
    )


async def acquire_ttm(
    *,
    apikey: str | None,
    client: AsyncClient | None,
    symbol: str,
    bypass_cache: bool = False,
    max_attempts: int = _MAX_ATTEMPTS,
    request_budget: ProviderRequestBudget | None = None,
    safe_http_failures: bool = False,
) -> RawTtmSnapshot:
    """Fetch one snapshot with bounded retries, preserving empty and failed outcomes.

    Invalid JSON, envelope shapes and company identities are integrity errors;
    they propagate rather than becoming optional coverage gaps.
    """
    symbol = symbol.strip().upper()
    if not symbol:
        raise ValueError("TTM acquisition requires a company symbol")
    if apikey is None or client is None:
        raise RuntimeError(
            "FMP TTM acquisition requires credentials and an HTTP client"
        )
    requested_at = datetime.now(timezone.utc)
    for attempt in range(max_attempts):
        another_attempt_remains = attempt + 1 < max_attempts
        try:
            response = await _request_ttm(
                client,
                request_budget,
                symbol=symbol,
                apikey=apikey,
                bypass_cache=bypass_cache,
            )
        except RequestError as error:
            if safe_http_failures and not is_provider_transport_error(error):
                raise RuntimeError(
                    f"FMP client failed for TTM ({type(error).__name__})"
                ) from None
            if another_attempt_remains:
                await asyncio.sleep(2 ** (attempt + 1))
                continue
            return _raw_snapshot(
                symbol,
                requested_at,
                observed_at=None,
                status=TtmAcquisitionStatus.REQUEST_FAILED,
                raw_data=None,
                failure_kind=TtmRequestFailureKind.TRANSPORT,
                retryable=True,
            )
        observed_at = datetime.now(timezone.utc)
        retryable = response.status_code == 429 or response.status_code >= 500
        if response.is_error:
            if retryable and another_attempt_remains:
                await asyncio.sleep(2 ** (attempt + 1))
                continue
            return _raw_snapshot(
                symbol,
                requested_at,
                observed_at=observed_at,
                status=TtmAcquisitionStatus.REQUEST_FAILED,
                raw_data=None if safe_http_failures else _response_data(response),
                failure_kind=TtmRequestFailureKind.HTTP,
                http_status=response.status_code,
                retryable=retryable,
            )
        # Do not convert redirects, invalid JSON, or provider error envelopes
        # into a successful unavailable-coverage outcome.
        if safe_http_failures and not response.is_success:
            raise ValueError(f"Unexpected FMP status {response.status_code} for TTM")
        response.raise_for_status()
        raw_data = response.json()
        validate_ttm_response(symbol, raw_data)
        return _raw_snapshot(
            symbol,
            requested_at,
            observed_at=observed_at,
            status=(
                TtmAcquisitionStatus.SUCCESS
                if raw_data
                else TtmAcquisitionStatus.UNAVAILABLE
            ),
            raw_data=raw_data,
            http_status=response.status_code,
        )
    raise RuntimeError("FMP TTM acquisition exhausted without an outcome")


async def _request_ttm(
    client: AsyncClient,
    budget: ProviderRequestBudget | None,
    *,
    symbol: str,
    apikey: str,
    bypass_cache: bool,
) -> Response:
    """Send one budgeted Key Metrics TTM request; transport errors propagate."""
    return await _get(
        client,
        budget,
        _URL,
        params={"symbol": symbol},
        headers=fmp_request_headers(apikey, bypass_cache=bypass_cache),
        timeout=30.0,
    )


def _raw_snapshot(
    symbol: str,
    requested_at: datetime,
    *,
    observed_at: datetime | None,
    status: TtmAcquisitionStatus,
    raw_data: JsonValue,
    failure_kind: TtmRequestFailureKind | None = None,
    http_status: int | None = None,
    retryable: bool | None = None,
) -> RawTtmSnapshot:
    """Record one request outcome with the fixed FMP TTM provenance for symbol."""
    return RawTtmSnapshot(
        provider=ProviderIdentity.FMP,
        dataset=FMPDataset.KEY_METRICS_TTM,
        symbol=symbol,
        request_params={"symbol": symbol},
        requested_at=requested_at,
        observed_at=observed_at,
        status=status,
        raw_data=raw_data,
        failure_kind=failure_kind,
        http_status=http_status,
        retryable=retryable,
    )


def validate_ttm_response(
    symbol: str, raw_data: JsonValue
) -> list[dict[str, JsonValue]]:
    """Reject malformed successful responses and evidence for another company."""
    if not isinstance(raw_data, list):
        raise ValueError("FMP TTM response must be a list")
    rows = []
    for row in raw_data:
        if not isinstance(row, dict) or row.get("symbol") != symbol:
            raise ValueError("FMP TTM response company does not match the request")
        rows.append(row)
    return rows


def _response_data(response: Response) -> JsonValue:
    """Retain an error response as JSON, or its original text when it is not JSON."""
    try:
        return response.json()
    except json.JSONDecodeError:
        return response.text


async def _get(
    client: AsyncClient, budget: ProviderRequestBudget | None, *args, **kwargs
) -> Response:
    if budget is None:
        return await client.get(*args, **kwargs)
    async with budget.attempt():
        return await client.get(*args, **kwargs)
