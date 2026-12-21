"""FMP quote interpretation, including optional currency from retained profiles."""

import math
from collections.abc import Sequence
from typing import Any

from app.external_apis.adapters.errors import provider_payload_error
from app.external_apis.adapters.fmp.catalog import FMPDataset
from app.external_apis.adapters.fmp.lineage import field_lineage
from app.external_apis.adapters.fmp.validation import validate_fmp_payload_set_identity
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts.memo import QuoteFactDraft
from app.domain.standardized_facts import ProviderPayloadInterpretationError


def _market_payload_error(
    payload: DurableProviderPayload | None,
    reason: str,
) -> ProviderPayloadInterpretationError:
    """Build a market interpretation error with Provider Payload lineage."""

    return provider_payload_error(
        payload=payload,
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.MARKET,
        dataset=None,
        reason=reason,
    )


def _select_market_symbol_row(
    payload: DurableProviderPayload,
    symbol: str,
) -> tuple[dict[str, Any], int]:
    """Select the FMP response row matching the requested market symbol."""

    if not isinstance(payload.raw_data, list) or not payload.raw_data:
        raise _market_payload_error(
            payload,
            "Expected a non-empty list-shaped market response",
        )

    selected_row = None
    selected_index = None
    for source_index, row in enumerate(payload.raw_data):
        if not isinstance(row, dict):
            raise _market_payload_error(
                payload,
                f"Expected a market record object at source_index={source_index}",
            )
        row_symbol = row.get("symbol")
        if (
            isinstance(row_symbol, str)
            and row_symbol.strip().upper() == symbol
            and selected_row is None
        ):
            selected_row = row
            selected_index = source_index

    if selected_row is None or selected_index is None:
        raise _market_payload_error(
            payload,
            f"Missing market row for symbol {symbol}",
        )
    return selected_row, selected_index


def _finite_market_number(
    row: dict[str, Any],
    source_key: str,
    field_name: str,
    payload: DurableProviderPayload,
) -> int | float:
    """Read one required finite FMP market number."""

    value = row.get(source_key)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise _market_payload_error(payload, f"{field_name} must be a finite number")
    return value


def interpret_fmp_quote_payloads(
    payloads: Sequence[DurableProviderPayload],
) -> QuoteFactDraft:
    """Interpret a required quote without requiring profile beta or currency."""
    quotes = [payload for payload in payloads if payload.dataset == FMPDataset.QUOTE]
    # A retained profile can supply currency; its absence is not fatal.
    profiles = [
        payload for payload in payloads if payload.dataset == FMPDataset.PROFILE
    ]
    if len(quotes) + len(profiles) != len(payloads):
        raise _market_payload_error(
            payloads[0] if payloads else None, "Unsupported quote dataset"
        )
    expected = (
        (FMPDataset.QUOTE, FMPDataset.PROFILE) if profiles else (FMPDataset.QUOTE,)
    )
    indexed, symbol = validate_fmp_payload_set_identity(
        payloads,
        domain=ProviderPayloadDomain.MARKET,
        expected_datasets=expected,
        scope_field="symbol",
    )
    payload = indexed[FMPDataset.QUOTE]
    row, index = _select_market_symbol_row(payload, symbol)
    price = _finite_market_number(row, "price", "Market Price", payload)
    if price <= 0:
        raise _market_payload_error(payload, "Market Price must be positive")
    metadata = {"market_price": field_lineage(payload, "price", index)}
    currency = row.get("currency")
    if isinstance(currency, str) and currency.strip():
        metadata["currency"] = field_lineage(payload, "currency", index)
    elif profiles:
        profile = indexed[FMPDataset.PROFILE]
        profile_row, profile_index = _select_market_symbol_row(profile, symbol)
        currency = profile_row.get("currency")
        if isinstance(currency, str) and currency.strip():
            metadata["currency"] = field_lineage(profile, "currency", profile_index)
    return QuoteFactDraft(
        symbol=symbol,
        market_price=float(price),
        currency=currency.strip()
        if isinstance(currency, str) and currency.strip()
        else None,
        source_observed_at=payload.observed_at,
        mapping_metadata={
            **metadata,
            "source_observed_at": payload.observed_at.isoformat()
            if payload.observed_at
            else None,
            "source_provider_payload_id": payload.source_provider_payload_id,
        },
    )
