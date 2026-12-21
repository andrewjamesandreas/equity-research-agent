"""Quote interpretation behavior at the concrete FMP provider seam."""

from datetime import datetime, timezone
from typing import Any, cast
from uuid import UUID

import pytest

from app.external_apis.adapters.fmp import FMPDataset, FMPProvider
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts import ProviderPayloadInterpretationError

_RESEARCH_JOB_ID = UUID("11111111-1111-1111-1111-111111111111")


def _market_payload(
    dataset: FMPDataset,
    raw_data: object,
    *,
    payload_id: int,
) -> DurableProviderPayload:
    return DurableProviderPayload(
        id=payload_id,
        research_job_id=_RESEARCH_JOB_ID,
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.MARKET,
        dataset=dataset,
        request_params={"symbol": "TSLA"},
        symbol="TSLA",
        raw_data=raw_data,
    )


def _complete_market_payloads() -> list[DurableProviderPayload]:
    return [
        _market_payload(
            FMPDataset.QUOTE,
            [
                {"symbol": "AAPL", "price": 213.55},
                {
                    "symbol": "TSLA",
                    "price": 200.0,
                    "volume": 123_456,
                },
            ],
            payload_id=20,
        ),
        _market_payload(
            FMPDataset.PROFILE,
            [
                {"symbol": "AAPL", "beta": 1.1, "currency": "USD"},
                {
                    "symbol": "TSLA",
                    "beta": 1.5,
                    "currency": "USD",
                    "companyName": "Tesla, Inc.",
                },
            ],
            payload_id=21,
        ),
    ]


def _duplicate_payload(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    return [*payloads, payloads[0]]


def _extra_payload(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    return [
        *payloads,
        _market_payload(
            FMPDataset.KEY_METRICS,
            [],
            payload_id=22,
        ),
    ]


def _wrong_provider(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    cast(Any, payloads[0]).provider = "OTHER"
    return payloads


def _wrong_domain(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].domain = ProviderPayloadDomain.FINANCIAL
    return payloads


def _mixed_job(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].research_job_id = UUID("22222222-2222-2222-2222-222222222222")
    return payloads


def _mixed_symbol(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].symbol = "MSFT"
    return payloads


def _missing_payload_id(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    cast(Any, payloads[0]).id = None
    return payloads


@pytest.mark.parametrize(
    "make_incompatible",
    [
        pytest.param(_duplicate_payload, id="duplicate"),
        pytest.param(_extra_payload, id="extra"),
        pytest.param(_wrong_provider, id="wrong-provider"),
        pytest.param(_wrong_domain, id="wrong-domain"),
        pytest.param(_mixed_job, id="mixed-job"),
        pytest.param(_mixed_symbol, id="mixed-symbol"),
        pytest.param(_missing_payload_id, id="missing-payload-id"),
    ],
)
def test_fmp_rejects_incompatible_quote_payload_sets(
    make_incompatible,
) -> None:
    payloads = make_incompatible(_complete_market_payloads())

    with pytest.raises(ProviderPayloadInterpretationError):
        FMPProvider.interpret_quote(payloads)


@pytest.mark.parametrize(
    ("dataset", "raw_data", "expected_reason"),
    [
        pytest.param(
            FMPDataset.QUOTE,
            [],
            "non-empty list",
            id="empty-quote-response",
        ),
        pytest.param(
            FMPDataset.PROFILE,
            {},
            "non-empty list",
            id="malformed-profile-response",
        ),
        pytest.param(
            FMPDataset.QUOTE,
            [None],
            "record object",
            id="malformed-quote-row",
        ),
        pytest.param(
            FMPDataset.QUOTE,
            [{"symbol": "AAPL", "price": 213.55}],
            "row for symbol TSLA",
            id="absent-quote-symbol-row",
        ),
        pytest.param(
            FMPDataset.PROFILE,
            [{"symbol": "AAPL", "beta": 1.1, "currency": "USD"}],
            "row for symbol TSLA",
            id="absent-profile-symbol-row",
        ),
    ],
)
def test_fmp_quote_interpretation_rejects_invalid_responses_and_rows(
    dataset: FMPDataset,
    raw_data: object,
    expected_reason: str,
) -> None:
    payloads = _complete_market_payloads()
    payload = next(item for item in payloads if item.dataset == dataset)
    payload.raw_data = raw_data

    with pytest.raises(ProviderPayloadInterpretationError) as exc_info:
        FMPProvider.interpret_quote(payloads)

    assert exc_info.value.provider == "FMP"
    assert exc_info.value.domain == ProviderPayloadDomain.MARKET
    assert exc_info.value.dataset == dataset
    assert exc_info.value.provider_payload_id == payload.id
    assert expected_reason in exc_info.value.reason


def test_quote_interpretation_accepts_missing_beta_and_retains_observation_time():

    payloads = _complete_market_payloads()
    payloads[1].raw_data[1].pop("beta")
    observed = datetime(2026, 10, 17, tzinfo=timezone.utc)
    payloads[0].observed_at = observed
    payloads[0].source_provider_payload_id = 12
    quote = FMPProvider.interpret_quote(payloads)
    assert quote.market_price == 200.0
    assert quote.currency == "USD"
    assert quote.source_observed_at == observed
    assert quote.mapping_metadata["source_provider_payload_id"] == 12
    assert quote.mapping_metadata["market_price"]["source_index"] == 1
    without_profile = FMPProvider.interpret_quote(payloads[:1])
    assert without_profile.currency is None


@pytest.mark.parametrize(
    "price", [True, False, 0, -1, None, "123", float("inf"), float("nan")]
)
def test_quote_interpretation_requires_a_usable_positive_price(price):
    payload = _complete_market_payloads()[0]
    payload.raw_data[1]["price"] = price
    with pytest.raises(ProviderPayloadInterpretationError):
        FMPProvider.interpret_quote([payload])
