"""Behavior tests for the memo FMP provider seam."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import (
    AsyncClient,
    HTTPStatusError,
    MockTransport,
    PoolTimeout,
    ReadTimeout,
    Request,
    Response,
)

import app.external_apis.adapters.fmp as fmp
from app.external_apis.adapters.fmp import (
    AcquisitionScope,
    FMPDataset,
    FMPProvider,
)
from app.external_apis.adapters.fmp.acquisition import FMPAcquisition
from app.external_apis.adapters.request_budget import ProviderRequestBudget
from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAcquisitionPolicy,
    FinancialAvailabilityFailure,
    FinancialEvidenceUnavailable,
    FinancialOutcomeAlreadySelected,
    FinancialUnavailableReason as Reason,
)


def test_acquisition_scope_normalizes_provider_request_identity() -> None:
    scope = AcquisitionScope(symbol="aapl", country="usa")

    assert scope.symbol == "AAPL"
    assert scope.country == "USA"


def test_fmp_package_exposes_the_provider_contract() -> None:
    assert fmp.__all__ == ["AcquisitionScope", "FMPDataset", "FMPProvider"]
    assert fmp.AcquisitionScope is AcquisitionScope
    assert fmp.FMPDataset is FMPDataset
    assert fmp.FMPProvider is FMPProvider


@pytest.mark.parametrize(
    ("status", "max_retries", "expected_attempts"),
    [(503, 2, 3), (429, 1, 2), (404, 2, 1)],
)
async def test_memo_quote_request_obeys_retry_policy(
    status: int, max_retries: int, expected_attempts: int
) -> None:
    client = AsyncMock(spec=AsyncClient)
    client.get.return_value = Response(
        status,
        request=Request("GET", "https://financialmodelingprep.com/stable/quote/"),
    )
    provider = FMPProvider(apikey="secret", client=client)
    policy = FinancialAcquisitionPolicy(max_provider_retries=max_retries)

    with (
        patch.object(FMPAcquisition._get.retry, "sleep", new=AsyncMock()),
        pytest.raises(HTTPStatusError),
    ):
        await provider.acquire_memo_category(
            FinancialAcquisitionCategory.QUOTE,
            AcquisitionScope(symbol="AAPL", country="USA"),
            policy,
        )

    assert client.get.await_count == expected_attempts


@pytest.mark.parametrize(
    ("status", "body", "reason", "attempts"),
    [
        (401, {}, Reason.CREDENTIAL_FAILURE, 1),
        (
            403,
            {"Error Message": "Invalid API KEY. Private detail"},
            Reason.CREDENTIAL_FAILURE,
            1,
        ),
        (
            403,
            {"Error Message": "Special Endpoint: private detail"},
            Reason.SUBSCRIPTION_EXCLUDED,
            1,
        ),
        (403, {"message": "Private detail"}, Reason.ACCESS_DENIED, 1),
        (404, {"message": "Symbol not found"}, Reason.MISSING_COVERAGE, 1),
        (200, [], Reason.MISSING_COVERAGE, 1),
        (429, {}, Reason.PROVIDER_RATE_LIMITED, 2),
        (503, {}, Reason.PROVIDER_SERVICE_FAILURE, 2),
    ],
)
async def test_optional_memo_preserves_safe_required_fmp_failure_after_retries(
    status, body, reason, attempts
):
    requests = []

    def respond(request):
        requests.append(request)
        return Response(status, json=body)

    async with AsyncClient(transport=MockTransport(respond)) as client:
        with (
            patch.object(FMPAcquisition._get.retry, "sleep", new=AsyncMock()),
            pytest.raises(FinancialEvidenceUnavailable) as caught,
        ):
            await FMPProvider(
                apikey="private-key", client=client
            ).acquire_memo_category(
                FinancialAcquisitionCategory.QUOTE,
                AcquisitionScope(symbol="AAPL", country="USA"),
                FinancialAcquisitionPolicy(max_provider_retries=1),
                allow_unavailable=True,
            )

    assert caught.value.failure == FinancialAvailabilityFailure(
        reason,
        FinancialAcquisitionCategory.QUOTE,
        None if status == 200 else status,
    )
    assert len(requests) == attempts
    assert "private" not in str(caught.value).lower()


@pytest.mark.parametrize(
    ("category", "error", "optional", "expected", "attempts"),
    [
        (
            FinancialAcquisitionCategory.QUOTE,
            ReadTimeout,
            True,
            FinancialEvidenceUnavailable,
            2,
        ),
        (FinancialAcquisitionCategory.QUOTE, PoolTimeout, True, RuntimeError, 1),
        (FinancialAcquisitionCategory.PEERS, PoolTimeout, True, RuntimeError, 1),
        (FinancialAcquisitionCategory.TTM, PoolTimeout, True, RuntimeError, 1),
        (FinancialAcquisitionCategory.QUOTE, PoolTimeout, False, PoolTimeout, 2),
    ],
)
async def test_only_legacy_memo_retries_local_pool_timeouts(
    category, error, optional, expected, attempts
):
    requests = []

    def respond(request):
        requests.append(request)
        raise error("private authenticated URL", request=request)

    async with AsyncClient(transport=MockTransport(respond)) as client:
        with (
            patch.object(FMPAcquisition._get.retry, "sleep", new=AsyncMock()),
            patch("app.external_apis.adapters.fmp.ttm.asyncio.sleep", new=AsyncMock()),
            pytest.raises(expected) as caught,
        ):
            await FMPProvider(
                apikey="private-key", client=client
            ).acquire_memo_category(
                category,
                AcquisitionScope(symbol="AAPL", country="USA"),
                FinancialAcquisitionPolicy(max_provider_retries=1),
                allow_unavailable=optional,
            )

    assert len(requests) == attempts
    if isinstance(caught.value, FinancialEvidenceUnavailable):
        assert caught.value.failure.reason == Reason.PROVIDER_TRANSPORT
    if optional:
        assert "private" not in str(caught.value)


async def test_memo_quote_checks_admission_before_retrying():
    requests = []
    budget = ProviderRequestBudget(max_requests=2, max_concurrency=1)

    async def verify():
        raise FinancialOutcomeAlreadySelected

    def respond(request):
        requests.append(request)
        return Response(503, json={})

    async with AsyncClient(transport=MockTransport(respond)) as client:
        with (
            budget.check_later_attempts(verify),
            patch.object(FMPAcquisition._get.retry, "sleep", new=AsyncMock()),
            pytest.raises(FinancialOutcomeAlreadySelected),
        ):
            await FMPProvider(apikey="test", client=client).acquire_memo_category(
                FinancialAcquisitionCategory.QUOTE,
                AcquisitionScope(symbol="AAPL", country="USA"),
                FinancialAcquisitionPolicy(max_provider_retries=1),
                request_budget=budget,
                allow_unavailable=True,
            )

    assert len(requests) == 1
