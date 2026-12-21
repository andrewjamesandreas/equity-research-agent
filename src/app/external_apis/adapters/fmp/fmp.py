"""Concrete memo provider module for Financial Modeling Prep."""

from collections.abc import Sequence
from datetime import datetime, timezone

import httpx
from typing import Any, Literal, assert_never

from app.external_apis.adapters.fmp.acquisition import (
    AcquisitionScope,
    FMPAcquisition,
)
from app.external_apis.adapters.fmp.availability import (
    is_provider_transport_error,
    unavailable_http_reason,
)
from app.external_apis.adapters.fmp.catalog import FMPDataset  # noqa: F401
from app.external_apis.adapters.fmp.market import (
    interpret_fmp_quote_payloads,
)
from app.external_apis.adapters.fmp.peers import interpret_fmp_peer_set
from app.external_apis.adapters.fmp.statement_history import (
    interpret_fmp_statement_history,
    interpret_fmp_memo_statements,
)
from app.external_apis.adapters.fmp.ttm import acquire_ttm, interpret_ttm
from app.domain.standardized_facts.ttm import TtmFactSnapshotDraft
from app.domain.financial_payloads import (
    DurableProviderPayload,
    DurableTtmSnapshot,
    PeerSet,
    ProviderIdentity,
    RawPeerSetPayload,
    RawProviderPayload,
)
from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAcquisitionPolicy,
    FinancialAvailabilityFailure,
    FinancialEvidenceUnavailable,
    FinancialUnavailableReason as Reason,
    PeerSetRequestFailure,
    RawFinancialAcquisition,
    RawPeerSetAcquisition,
    RawQuoteAcquisition,
    RawStatementsAcquisition,
    RawTtmAcquisition,
)
from app.external_apis.adapters.request_budget import ProviderRequestBudget
from app.external_apis.adapters.fmp.memo_acquisition import (
    can_reuse_memo,
    reporting_periods,
    latest_filing_at,
)
from app.domain.standardized_facts import (
    FinancialFactDraft,
)
from app.domain.standardized_facts.memo import QuoteFactDraft


class FMPProvider:
    """Acquire and interpret statements, quotes, peers and TTM evidence from FMP."""

    def __init__(
        self,
        apikey: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.apikey = apikey
        self.client = client
        self._acquisition = FMPAcquisition(apikey, client)

    async def acquire_memo_category(
        self,
        category: FinancialAcquisitionCategory,
        scope: AcquisitionScope,
        policy: FinancialAcquisitionPolicy,
        *,
        request_budget: ProviderRequestBudget | None = None,
        allow_unavailable: bool = False,
    ) -> RawFinancialAcquisition:
        """Fetch one memo category, bypassing HTTP caches before claiming a check."""
        acquisition = FMPAcquisition(
            self.apikey,
            self.client,
            max_attempts=policy.max_provider_retries + 1,
            request_budget=request_budget,
            retry_local_errors=not allow_unavailable,
        )
        match category:
            case (
                FinancialAcquisitionCategory.STATEMENTS
                | FinancialAcquisitionCategory.QUOTE
            ):
                return await self._acquire_required(
                    acquisition,
                    category,
                    scope,
                    policy,
                    allow_unavailable=allow_unavailable,
                )
            case FinancialAcquisitionCategory.PEERS:
                return await self._acquire_peer_set(
                    acquisition, scope, allow_unavailable=allow_unavailable
                )
            case FinancialAcquisitionCategory.TTM:
                return RawTtmAcquisition(
                    ttm=await acquire_ttm(
                        apikey=self.apikey,
                        client=self.client,
                        symbol=scope.symbol,
                        bypass_cache=True,
                        max_attempts=policy.max_provider_retries + 1,
                        request_budget=request_budget,
                        safe_http_failures=allow_unavailable,
                    )
                )
            case _:
                assert_never(category)

    async def _acquire_peer_set(
        self,
        acquisition: FMPAcquisition,
        scope: AcquisitionScope,
        *,
        allow_unavailable: bool,
    ) -> RawPeerSetAcquisition:
        category = FinancialAcquisitionCategory.PEERS
        requested_at = datetime.now(timezone.utc)
        try:
            peer_set = await acquisition.acquire_peer_set(
                scope.symbol, bypass_cache=True
            )
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if not 400 <= status <= 599:
                if allow_unavailable:
                    raise ValueError(
                        f"Unexpected FMP status {status} for {category}"
                    ) from None
                raise
            return RawPeerSetAcquisition(
                peer_set_failure=PeerSetRequestFailure(
                    provider=ProviderIdentity.FMP,
                    subject_symbol=scope.symbol,
                    requested_at=requested_at,
                    observed_at=datetime.now(timezone.utc),
                    failure_kind="http",
                    http_status=status,
                    retryable=status == 429 or status >= 500,
                )
            )
        except httpx.RequestError as error:
            if allow_unavailable and not is_provider_transport_error(error):
                raise RuntimeError(
                    f"FMP client failed for {category} ({type(error).__name__})"
                ) from None
            return RawPeerSetAcquisition(
                peer_set_failure=PeerSetRequestFailure(
                    provider=ProviderIdentity.FMP,
                    subject_symbol=scope.symbol,
                    requested_at=requested_at,
                    failure_kind="transport",
                    retryable=True,
                )
            )
        self.interpret_peer_set(peer_set)
        return RawPeerSetAcquisition(peer_set=peer_set)

    @staticmethod
    async def _acquire_required(
        acquisition: FMPAcquisition,
        category: Literal[
            FinancialAcquisitionCategory.STATEMENTS,
            FinancialAcquisitionCategory.QUOTE,
        ],
        scope: AcquisitionScope,
        policy: FinancialAcquisitionPolicy,
        *,
        allow_unavailable: bool,
    ) -> RawFinancialAcquisition:
        try:
            match category:
                case FinancialAcquisitionCategory.STATEMENTS:
                    return RawStatementsAcquisition(
                        payloads=tuple(
                            await acquisition.acquire_statement_history(
                                scope,
                                annual_observations=policy.annual_observations,
                                quarterly_limit=policy.quarterly_request_limit,
                                bypass_cache=True,
                            )
                        )
                    )
                case FinancialAcquisitionCategory.QUOTE:
                    quote = await acquisition.acquire_quote(scope)
                case _:
                    assert_never(category)
        except httpx.HTTPStatusError as error:
            if not allow_unavailable:
                raise
            reason = unavailable_http_reason(error)
            status = error.response.status_code
            if reason is None:
                raise ValueError(
                    f"Unexpected FMP status {status} for {category}"
                ) from None
            raise FinancialEvidenceUnavailable(
                FinancialAvailabilityFailure(reason, category, status)
            ) from None
        except (httpx.RequestError, TimeoutError) as error:
            if not allow_unavailable:
                raise
            if not is_provider_transport_error(error):
                raise RuntimeError(
                    f"FMP client failed for {category} ({type(error).__name__})"
                ) from None
            raise FinancialEvidenceUnavailable(
                FinancialAvailabilityFailure(Reason.PROVIDER_TRANSPORT, category)
            ) from None
        if allow_unavailable and quote.raw_data == []:
            raise FinancialEvidenceUnavailable(
                FinancialAvailabilityFailure(Reason.MISSING_COVERAGE, category)
            )
        return RawQuoteAcquisition(payload=quote)

    @staticmethod
    def can_reuse_memo_category(
        scope: AcquisitionScope,
        evidence: RawFinancialAcquisition,
        policy: FinancialAcquisitionPolicy,
    ) -> bool:
        """Hide provider dataset and request-policy compatibility from callers."""
        return can_reuse_memo(scope, evidence, policy)

    @staticmethod
    def memo_reporting_periods(evidence: RawFinancialAcquisition) -> tuple[str, ...]:
        """Return explicit provider reporting periods independently of check time."""
        return reporting_periods(evidence)

    @staticmethod
    def memo_latest_filing_at(evidence: RawFinancialAcquisition) -> datetime | None:
        """Retain reported filing time separately from a successful request."""
        return latest_filing_at(evidence)

    def validate_memo_payloads(
        self,
        category: FinancialAcquisitionCategory,
        payloads: tuple[DurableProviderPayload, ...],
        policy: FinancialAcquisitionPolicy,
    ) -> None:
        """Validate durable payloads before the caller selects their identities."""
        match category:
            case FinancialAcquisitionCategory.STATEMENTS:
                self.interpret_statement_history(
                    payloads, annual_observations=policy.annual_observations
                )
            case FinancialAcquisitionCategory.QUOTE:
                self.interpret_quote(payloads)
            case FinancialAcquisitionCategory.PEERS | FinancialAcquisitionCategory.TTM:
                pass
            case _:
                assert_never(category)

    @staticmethod
    def interpret_peer_set(payload: RawPeerSetPayload) -> PeerSet:
        """Return distinct peer requests and explanations tied to source rows."""
        return interpret_fmp_peer_set(payload)

    @staticmethod
    def interpret_ttm(payload: DurableTtmSnapshot) -> tuple[TtmFactSnapshotDraft, ...]:
        """Interpret durable subject or peer TTM evidence without persistence."""
        return interpret_ttm(payload)

    def can_reuse_statement_history(
        self,
        scope: AcquisitionScope,
        payloads: Sequence[RawProviderPayload],
        *,
        annual_observations: int = 5,
        quarterly_limit: int = 24,
    ) -> bool:
        """Check explicit statement request identities and sufficient coverage."""
        return self._acquisition.can_reuse_statement_history(
            scope,
            payloads,
            annual_observations=annual_observations,
            quarterly_limit=quarterly_limit,
        )

    @staticmethod
    def interpret_statement_history(
        payloads: Sequence[DurableProviderPayload],
        *,
        annual_observations: int = 5,
    ) -> list[FinancialFactDraft]:
        """Interpret explicit statement requests and select the agreed fiscal history."""
        return interpret_fmp_statement_history(
            payloads, annual_observations=annual_observations
        )

    @staticmethod
    def interpret_quote(payloads: Sequence[DurableProviderPayload]) -> QuoteFactDraft:
        """Interpret memo quote inputs without legacy WACC prerequisites."""
        return interpret_fmp_quote_payloads(payloads)

    @staticmethod
    def interpret_memo_statements(
        payloads: Sequence[DurableProviderPayload],
        *,
        annual_observations: int = 5,
    ) -> list[FinancialFactDraft]:
        """Interpret statement history while leaving optional legacy key metrics unused."""
        return interpret_fmp_memo_statements(
            payloads, annual_observations=annual_observations
        )
