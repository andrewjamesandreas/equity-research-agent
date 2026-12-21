"""FMP HTTP acquisition, request metadata, and payload reuse policy."""

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from httpx import AsyncClient, HTTPStatusError, RequestError
from tenacity import (
    RetryCallState,
    retry,
    wait_exponential,
)

from app.external_apis.adapters.fmp.availability import is_provider_transport_error
from app.external_apis.adapters.fmp.catalog import (
    FMP_ENDPOINT_PATH_BY_DATASET,
    FMP_STATEMENT_DATASETS,
    FMPDataset,
)
from app.external_apis.adapters.request_budget import ProviderRequestBudget
from app.domain.financial_payloads import (
    ProviderIdentity,
    ProviderPayloadDomain,
    RawPeerSetPayload,
    RawProviderPayload,
)
from app.external_apis.adapters.fmp.peers import normalize_subject_symbol
from app.external_apis.adapters.fmp.validation import request_limit

_logger = logging.getLogger(__name__)
_FMP_API_BASE_URL = "https://financialmodelingprep.com/stable"


def fmp_request_headers(apikey: str, *, bypass_cache: bool = False) -> dict[str, str]:
    """Return the headers for one FMP request, carrying the API key.

    FMP accepts the key as an `apikey` header, which keeps it out of request
    URLs and therefore out of HTTP error text, logs and saved failure details.
    """
    headers = {"apikey": apikey}
    if bypass_cache:
        headers["Cache-Control"] = "no-cache, no-store"
    return headers


@dataclass(frozen=True)
class AcquisitionScope:
    """Provider request identity shared by fresh acquisition and reuse checks."""

    symbol: str
    country: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "country", self.country.strip().upper())


@dataclass(frozen=True)
class _RequestContext:
    """FMP request parameters and durable scope metadata for one domain."""

    request_params: dict[str, str]
    outbound_params: dict[str, str]
    symbol: str | None
    country: str | None


def _should_retry_request(state: RetryCallState) -> bool:
    """Retry upstream failures and preserve the legacy policy for local errors."""
    exception = None if state.outcome is None else state.outcome.exception()
    if isinstance(exception, HTTPStatusError):
        return (
            exception.response.status_code >= 500
            or exception.response.status_code == 429
        )
    return isinstance(exception, RequestError) and (
        state.args[0]._retry_local_errors or is_provider_transport_error(exception)
    )


def _log_retry(state: RetryCallState) -> None:
    # HTTP exceptions include authenticated URLs; retain only safe attempt counts.
    _logger.warning("Retrying FMP request after attempt %d", state.attempt_number)


_retry_fmp_request = retry(
    stop=lambda state: state.attempt_number >= state.args[0]._max_attempts,
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=_should_retry_request,
    before_sleep=_log_retry,
    reraise=True,
)


class FMPAcquisition:
    """Acquire memo evidence and assess statement-history reuse eligibility."""

    def __init__(
        self,
        apikey: str | None,
        client: AsyncClient | None,
        *,
        max_attempts: int = 3,
        request_budget: ProviderRequestBudget | None = None,
        retry_local_errors: bool = True,
    ) -> None:
        self.apikey = apikey
        self.client = client
        self._max_attempts = max_attempts
        self._request_budget = request_budget
        self._retry_local_errors = retry_local_errors

    async def acquire_peer_set(
        self, subject_symbol: str, *, bypass_cache: bool = False
    ) -> RawPeerSetPayload:
        """Acquire raw Stock Peers for one subject company."""
        symbol = normalize_subject_symbol(subject_symbol)
        if self.apikey is None or self.client is None:
            raise RuntimeError(
                "FMP acquisition requires credentials and an HTTP client"
            )
        raw_data = await self._get(
            f"{_FMP_API_BASE_URL}/{FMPDataset.STOCK_PEERS}",
            {"symbol": symbol},
            bypass_cache=bypass_cache,
        )
        return RawPeerSetPayload(
            provider=ProviderIdentity.FMP,
            dataset=FMPDataset.STOCK_PEERS,
            subject_symbol=symbol,
            request_params={"symbol": symbol},
            observed_at=datetime.now(timezone.utc),
            raw_data=raw_data,
        )

    async def acquire_statement_history(
        self,
        scope: AcquisitionScope,
        *,
        annual_observations: int = 5,
        quarterly_limit: int = 24,
        bypass_cache: bool = False,
    ) -> list[RawProviderPayload]:
        """Acquire explicit annual and quarterly evidence for all statements."""
        _validate_history_limits(annual_observations, quarterly_limit)
        if self.apikey is None or self.client is None:
            raise RuntimeError(
                "FMP acquisition requires credentials and an HTTP client"
            )
        tasks = [
            asyncio.create_task(
                self._fetch_payload(
                    scope,
                    ProviderPayloadDomain.FINANCIAL,
                    dataset,
                    request_params={"period": period, "limit": str(limit)},
                    bypass_cache=bypass_cache,
                )
            )
            for dataset in FMP_STATEMENT_DATASETS
            for period, limit in (
                ("annual", annual_observations),
                ("quarter", quarterly_limit),
            )
        ]
        try:
            return list(await asyncio.gather(*tasks))
        finally:
            # A failed or cancelled delivery must not leave sibling HTTP work running.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def acquire_quote(self, scope: AcquisitionScope) -> RawProviderPayload:
        """Fetch a memo quote with an actual upstream request."""
        return await self._fetch_payload(
            scope, ProviderPayloadDomain.MARKET, FMPDataset.QUOTE, bypass_cache=True
        )

    @staticmethod
    def can_reuse_statement_history(
        scope: AcquisitionScope,
        payloads: Sequence[RawProviderPayload],
        *,
        annual_observations: int = 5,
        quarterly_limit: int = 24,
    ) -> bool:
        """Require both request periods and sufficient explicit requested coverage."""
        _validate_history_limits(annual_observations, quarterly_limit)
        expected = {
            (str(dataset), period): limit
            for dataset in FMP_STATEMENT_DATASETS
            for period, limit in (
                ("annual", annual_observations),
                ("quarter", quarterly_limit),
            )
        }
        if len(payloads) != len(expected):
            return False
        seen: set[tuple[str, str]] = set()
        for payload in payloads:
            params = payload.request_params
            period = params.get("period")
            if set(params) != {"symbol", "period", "limit"} or not isinstance(
                period, str
            ):
                return False
            key = (payload.dataset, period)
            if key not in expected or key in seen:
                return False
            if (
                payload.provider != ProviderIdentity.FMP
                or payload.domain != ProviderPayloadDomain.FINANCIAL
                or payload.symbol != scope.symbol
                or payload.country is not None
                or params.get("symbol") != scope.symbol
            ):
                return False
            try:
                limit = request_limit(params.get("limit"))
            except ValueError:
                return False
            if limit is None or limit < expected[key]:
                return False
            seen.add(key)
        return seen == expected.keys()

    async def _fetch_payload(
        self,
        scope: AcquisitionScope,
        domain: ProviderPayloadDomain,
        dataset: FMPDataset,
        *,
        request_params: dict[str, str] | None = None,
        bypass_cache: bool = False,
    ) -> RawProviderPayload:
        """Fetch one endpoint and construct its credential-safe payload."""
        request_context = self._request_context(domain, scope)
        params = {**request_context.request_params, **(request_params or {})}
        raw_data = await self._get(
            self._dataset_url(dataset),
            {
                **request_context.outbound_params,
                **(request_params or {}),
            },
            bypass_cache=bypass_cache,
        )
        return RawProviderPayload(
            provider=ProviderIdentity.FMP,
            domain=domain,
            dataset=dataset,
            request_params=params,
            raw_data=raw_data,
            symbol=request_context.symbol,
            country=request_context.country,
            observed_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _request_context(
        domain: ProviderPayloadDomain,
        scope: AcquisitionScope,
    ) -> _RequestContext:
        """Return FMP request and Provider Payload scope policy."""
        if domain in {ProviderPayloadDomain.FINANCIAL, ProviderPayloadDomain.MARKET}:
            params = {"symbol": scope.symbol}
            return _RequestContext(params, params, scope.symbol, None)
        raise ValueError(f"Unsupported FMP acquisition domain: {domain}")

    @staticmethod
    def _dataset_url(dataset: FMPDataset) -> str:
        """Return the FMP endpoint URL for one provider-native dataset."""
        return f"{_FMP_API_BASE_URL}/{FMP_ENDPOINT_PATH_BY_DATASET[dataset]}"

    @_retry_fmp_request
    async def _get(
        self, url: str, params: dict[str, Any], *, bypass_cache: bool = False
    ) -> Any:
        """Perform one authenticated FMP request with retry behavior.

        The API key travels in the `apikey` header, never the URL, so request
        URLs and HTTP error text cannot carry it.
        """
        if self.client is None or self.apikey is None:
            raise RuntimeError(
                "FMP acquisition requires credentials and an HTTP client"
            )
        headers = fmp_request_headers(self.apikey, bypass_cache=bypass_cache)
        if self._request_budget is None:
            response = await self.client.get(url, params=params, headers=headers)
        else:
            async with self._request_budget.attempt():
                response = await self.client.get(url, params=params, headers=headers)
        _logger.info(
            "FMP Outgoing: %s - %s", response.request.url.path, response.status_code
        )
        response.raise_for_status()
        data = json.loads(response.text)
        if data is None:
            raise ValueError(f"Null response from {url}")
        return data


def _validate_history_limits(annual_observations: int, quarterly_limit: int) -> None:
    """Reject nonpositive or noninteger request coverage before acquisition."""
    for limit in (annual_observations, quarterly_limit):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("Statement history limits must be positive integers")
