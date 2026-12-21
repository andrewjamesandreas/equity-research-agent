"""FMP facade hides complete memo history request-policy compatibility."""

import httpx
import pytest

from app.external_apis.adapters.fmp import AcquisitionScope, FMPProvider
from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAcquisitionPolicy,
    RawStatementsAcquisition,
)


@pytest.mark.parametrize(
    "incompatibility",
    [
        "annual_only",
        "implicit_annual",
        "short_annual",
        "short_quarter",
        "filtered",
        "wrong_symbol",
        "wrong_dataset",
        "wrong_provider",
        "wrong_country",
    ],
)
async def test_facade_rejects_incompatible_history_requests(incompatibility):
    policy = FinancialAcquisitionPolicy()
    scope = AcquisitionScope(symbol="AAPL", country="USA")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    ) as client:
        provider = FMPProvider(apikey="test", client=client)
        acquired = await provider.acquire_memo_category(
            FinancialAcquisitionCategory.STATEMENTS, scope, policy
        )
    assert provider.can_reuse_memo_category(scope, acquired, policy)
    payloads = list(acquired.payloads)
    original = payloads[0]
    params = dict(original.request_params)
    if incompatibility == "annual_only":
        payloads = [p for p in payloads if p.request_params["period"] == "annual"]
    elif incompatibility == "implicit_annual":
        params.pop("period")
    elif incompatibility == "short_annual":
        params["limit"] = "4"
    elif incompatibility == "short_quarter":
        original = payloads[1]
        params = {**original.request_params, "limit": "4"}
        payloads[1] = original.model_copy(update={"request_params": params})
    elif incompatibility == "filtered":
        params["year"] = "2025"
    elif incompatibility == "wrong_symbol":
        params["symbol"] = "MSFT"
    else:
        field, value = {
            "wrong_dataset": ("dataset", "unrelated-endpoint"),
            "wrong_provider": ("provider", "OTHER"),
            "wrong_country": ("country", "USA"),
        }[incompatibility]
        payloads[0] = original.model_copy(update={field: value})
    if incompatibility in {
        "implicit_annual",
        "short_annual",
        "filtered",
        "wrong_symbol",
    }:
        payloads[0] = original.model_copy(update={"request_params": params})
    assert not provider.can_reuse_memo_category(
        scope,
        RawStatementsAcquisition(payloads=tuple(payloads)),
        policy,
    )
