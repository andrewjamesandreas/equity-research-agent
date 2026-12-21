"""FMP peer acquisition retains evidence; interpretation normalizes only requests."""

import copy
from datetime import datetime, timezone

import httpx
import pytest

from app.external_apis.adapters.fmp.acquisition import FMPAcquisition
from app.external_apis.adapters.fmp.peers import interpret_fmp_peer_set


async def test_peer_response_preserves_original_members_and_explains_exclusions():
    original = [
        {"symbol": " msft ", "companyName": "Microsoft", "price": 412.5},
        {"symbol": "MSFT", "unknown": {"retained": True}},
        {"symbol": " aapl "},
        {"symbol": "GOOGL"},
    ]
    received = []

    def respond(request):
        received.append(request)
        return httpx.Response(200, json=original)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        acquisition = FMPAcquisition(apikey="secret", client=client)
        before = datetime.now(timezone.utc)
        payload = await acquisition.acquire_peer_set(" aapl ")
        peers = interpret_fmp_peer_set(payload)

    assert received[0].url.path == "/stable/stock-peers"
    assert dict(received[0].url.params) == {"symbol": "AAPL"}
    assert received[0].headers["apikey"] == "secret"
    assert payload.provider == "FMP"
    assert payload.subject_symbol == "AAPL"
    assert payload.dataset == "stock-peers"
    assert payload.request_params == {"symbol": "AAPL"}
    assert payload.raw_data == original
    assert before <= payload.observed_at <= datetime.now(timezone.utc)
    assert peers.request_symbols == ("MSFT", "GOOGL")
    assert [item.model_dump() for item in peers.exclusions] == [
        {"source_index": 1, "symbol": "MSFT", "reason": "duplicate"},
        {"source_index": 2, "symbol": "AAPL", "reason": "subject"},
    ]
    # Interpretation cannot change the response later used for Bronze evidence.
    detached = copy.deepcopy(payload.raw_data)
    interpret_fmp_peer_set(payload)
    assert payload.raw_data == detached


async def test_empty_success_is_an_empty_peer_set_with_original_evidence():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    ) as client:
        payload = await FMPAcquisition(apikey="secret", client=client).acquire_peer_set(
            "AAPL"
        )
        peers = interpret_fmp_peer_set(payload)

    assert payload.raw_data == []
    assert peers.request_symbols == ()
    assert peers.exclusions == ()


@pytest.mark.parametrize("symbol", ["", "  "])
async def test_blank_subject_is_rejected_before_request(symbol):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP call"))
    ) as client:
        with pytest.raises(ValueError, match="symbol"):
            await FMPAcquisition(apikey="secret", client=client).acquire_peer_set(
                symbol
            )


@pytest.mark.parametrize(
    "response",
    [
        {"Error Message": "Invalid API KEY"},
        [{"companyName": "Missing symbol"}],
        [{"symbol": "   "}],
        [{"symbol": 123}],
    ],
)
async def test_malformed_success_is_not_interpreted_as_empty_peers(response):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
    ) as client:
        payload = await FMPAcquisition(apikey="secret", client=client).acquire_peer_set(
            "AAPL"
        )
        with pytest.raises(ValueError):
            interpret_fmp_peer_set(payload)
    assert payload.raw_data == response


async def test_request_failure_is_distinct_from_a_successful_empty_peer_set():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(403))
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await FMPAcquisition(apikey="secret", client=client).acquire_peer_set(
                "AAPL"
            )
