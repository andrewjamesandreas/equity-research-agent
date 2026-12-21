"""Key Metrics TTM acquisition through the FMP TTM acquisition function."""

from datetime import datetime, timezone

import httpx
import pytest
from unittest.mock import AsyncMock, call

from app.external_apis.adapters.fmp.ttm import acquire_ttm


@pytest.mark.asyncio
async def test_acquire_ttm_keeps_complete_response_and_safe_provenance():
    raw = [{"symbol": "MSFT", "enterpriseValueTTM": 123.5, "unknown": {"x": 0}}]
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=raw)

    before = datetime.now(timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        snapshot = await acquire_ttm(
            apikey="secret-key", client=client, symbol=" msft "
        )

    assert requests[0].url.path == "/stable/key-metrics-ttm"
    assert dict(requests[0].url.params) == {"symbol": "MSFT"}
    assert requests[0].headers["apikey"] == "secret-key"
    assert snapshot.symbol == "MSFT"
    assert snapshot.provider == "FMP"
    assert snapshot.dataset == "key-metrics-ttm"
    assert snapshot.status == "success"
    assert snapshot.raw_data == raw
    assert snapshot.request_params == {"symbol": "MSFT"}
    assert before <= snapshot.requested_at <= snapshot.observed_at
    assert snapshot.failure_kind is None
    assert "secret-key" not in snapshot.model_dump_json()
    assert "fiscal_year" not in type(snapshot).model_fields
    assert "fiscal_period_end" not in type(snapshot).model_fields


@pytest.mark.asyncio
async def test_empty_ttm_response_is_unavailable_coverage():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    ) as client:
        snapshot = await acquire_ttm(apikey="secret", client=client, symbol="IPO")
    assert snapshot.status == "unavailable"
    assert snapshot.raw_data == []
    assert snapshot.failure_kind is None
    assert snapshot.http_status == 200
    assert snapshot.observed_at is not None


@pytest.mark.parametrize(
    "raw",
    [
        [{"symbol": "OTHER"}],
        [{"symbol": "AAPL"}, {"symbol": "OTHER"}],
        [{}],
        {"Error Message": "No access"},
        None,
    ],
)
@pytest.mark.asyncio
async def test_ttm_rejects_incorrect_company_and_malformed_coverage(raw):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=raw))
    ) as client:
        with pytest.raises(ValueError):
            await acquire_ttm(apikey="secret", client=client, symbol="AAPL")


@pytest.mark.parametrize(
    "status,attempts,retryable", [(403, 1, False), (429, 3, True), (503, 3, True)]
)
@pytest.mark.asyncio
async def test_ttm_http_failure_keeps_response_and_bounded_safe_diagnostics(
    status, attempts, retryable, monkeypatch, caplog
):
    sleep = AsyncMock()
    monkeypatch.setattr("app.external_apis.adapters.fmp.ttm.asyncio.sleep", sleep)
    requests = []
    body = {"Error Message": "subscription is unavailable"}

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        snapshot = await acquire_ttm(apikey="secret-key", client=client, symbol="AAPL")

    assert len(requests) == attempts
    assert sleep.await_args_list == [call(2), call(4)][: attempts - 1]
    assert snapshot.status == "request_failed"
    assert snapshot.failure_kind == "http"
    assert snapshot.http_status == status
    assert snapshot.retryable is retryable
    assert snapshot.raw_data == body
    assert snapshot.observed_at is not None
    assert "secret-key" not in snapshot.model_dump_json()
    assert "secret-key" not in caplog.text


@pytest.mark.asyncio
async def test_ttm_transport_failure_does_not_invent_response_or_coverage(monkeypatch):
    monkeypatch.setattr("app.external_apis.adapters.fmp.ttm.asyncio.sleep", AsyncMock())
    requests = []

    def respond(request):
        requests.append(request)
        raise httpx.ReadTimeout("secret-key must not be retained", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        snapshot = await acquire_ttm(apikey="secret-key", client=client, symbol="AAPL")

    assert len(requests) == 3
    assert snapshot.status == "request_failed"
    assert snapshot.failure_kind == "transport"
    assert snapshot.raw_data is None
    assert snapshot.http_status is None
    assert snapshot.observed_at is None
    assert snapshot.retryable is True
    assert "secret-key" not in snapshot.model_dump_json()


@pytest.mark.asyncio
async def test_ttm_transient_failure_can_recover(monkeypatch):
    monkeypatch.setattr("app.external_apis.adapters.fmp.ttm.asyncio.sleep", AsyncMock())
    responses = iter(
        [
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=[{"symbol": "AAPL"}]),
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: next(responses))
    ) as client:
        snapshot = await acquire_ttm(apikey="secret", client=client, symbol="AAPL")
    assert snapshot.status == "success"
    assert snapshot.failure_kind is None


@pytest.mark.parametrize(
    "apikey,symbol,error,message",
    [
        (None, " ", ValueError, "requires a company symbol"),
        (None, "AAPL", RuntimeError, "requires credentials and an HTTP client"),
    ],
)
@pytest.mark.asyncio
async def test_ttm_requires_a_symbol_before_credentials(apikey, symbol, error, message):
    async with httpx.AsyncClient() as client:
        with pytest.raises(error, match=message):
            await acquire_ttm(apikey=apikey, client=client, symbol=symbol)


@pytest.mark.asyncio
async def test_safe_ttm_failures_drop_provider_bodies_and_local_client_errors():
    def respond(request):
        if request.url.params["symbol"] == "LOCAL":
            raise httpx.UnsupportedProtocol("secret-key", request=request)
        if request.url.params["symbol"] == "MOVED":
            return httpx.Response(302, headers={"Location": "https://example.com"})
        return httpx.Response(403, json={"Error Message": "secret-key"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        async def acquire(symbol):
            return await acquire_ttm(
                apikey="secret-key",
                client=client,
                symbol=symbol,
                safe_http_failures=True,
            )

        snapshot = await acquire("AAPL")
        with pytest.raises(RuntimeError, match="UnsupportedProtocol") as local:
            await acquire("LOCAL")
        with pytest.raises(ValueError, match="Unexpected FMP status 302"):
            await acquire("MOVED")

    assert snapshot.status == "request_failed"
    assert snapshot.http_status == 403
    assert snapshot.raw_data is None
    assert local.value.__cause__ is None and local.value.__suppress_context__
