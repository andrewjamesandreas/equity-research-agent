"""Category reuse and durable selection for callable financial memo acquisition."""

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from types import MappingProxyType
from typing import AsyncContextManager, Literal, assert_never, overload
from uuid import UUID, uuid4

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.settings import settings
from app.external_apis.adapters import fmp, request_budget as budget_adapter, resolver
from app.domain.financial_acquisitions import FinancialAcquisitionCategory as Category
from app.domain import financial_acquisitions, financial_payloads
from database.crud.financial import acquisition_reuse

ProviderSession = Callable[[], AsyncContextManager[fmp.FMPProvider]]
LockFactory = Callable[[str], AsyncContextManager[object]]
Clock = Callable[[], datetime]


@dataclass(frozen=True)
class CategoryRules:
    """Reuse and freshness rules that differ only in data between categories."""

    subject_only: bool
    """The requested symbol must be the ResearchJob subject."""
    reusable: bool
    """Another job's checked selection may be cloned instead of fetched."""
    max_age_seconds: Callable[[financial_acquisitions.FinancialAcquisitionPolicy], int]
    """The saved policy window within which a checked selection stays fresh."""


CATEGORY_RULES: Mapping[Category, CategoryRules] = MappingProxyType(
    {
        Category.STATEMENTS: CategoryRules(
            subject_only=True,
            reusable=True,
            max_age_seconds=lambda policy: policy.statements_max_age_seconds,
        ),
        Category.QUOTE: CategoryRules(
            subject_only=True,
            reusable=False,
            max_age_seconds=lambda policy: policy.quote_max_age_seconds,
        ),
        Category.PEERS: CategoryRules(
            subject_only=True,
            reusable=True,
            max_age_seconds=lambda policy: policy.peer_set_max_age_seconds,
        ),
        Category.TTM: CategoryRules(
            subject_only=False,
            reusable=True,
            max_age_seconds=lambda policy: policy.ttm_max_age_seconds,
        ),
    }
)


class FinancialPreparationDeadline:
    """Track whether a timed-out acquisition was waiting on FMP or local work."""

    def __init__(self, timeout: asyncio.Timeout) -> None:
        self._timeout = timeout
        self._provider_tasks: set[object] = set()
        self._provider_category: Category | None = None
        self._local_timeout = False

    @contextmanager
    def acquisition(self) -> Iterator[None]:
        """Track timeouts across the complete acquisition, including storage."""
        try:
            yield
        except asyncio.CancelledError:
            if (
                self._timeout.expired()
                and asyncio.current_task() not in self._provider_tasks
            ):
                self._local_timeout = True
            raise

    @contextmanager
    def provider(self, category: Category) -> Iterator[None]:
        """Track only cancellation delivered while awaiting the provider."""
        try:
            yield
        except asyncio.CancelledError:
            if self._timeout.expired():
                self._provider_tasks.add(asyncio.current_task())
                self._provider_category = category
            raise

    @property
    def provider_timeout(
        self,
    ) -> Category | None:
        """Return the provider category only when no competing local work expired."""
        return None if self._local_timeout else self._provider_category


@dataclass(frozen=True)
class _CategoryRequest:
    """One owned category selection, validated before any lock is taken."""

    job_id: UUID
    user_id: UUID
    category: Category
    scope: fmp.AcquisitionScope
    policy: financial_acquisitions.FinancialAcquisitionPolicy
    request_budget: budget_adapter.ProviderRequestBudget
    deadline: FinancialPreparationDeadline

    @property
    def rules(self) -> CategoryRules:
        return CATEGORY_RULES[self.category]

    @property
    def lock_key(self) -> str:
        return f"{self.category}:{self.scope.symbol}"


@dataclass(frozen=True)
class _PreviousCheck:
    """Another job's latest check that a new selection may clone or compare."""

    reusable: financial_acquisitions.MemoAcquisition | None
    """The first provider-compatible selection of a reusable category."""
    freshness: financial_acquisitions.FinancialAcquisitionFreshness | None
    """The check a fresh request compares its content and periods against."""


@dataclass(frozen=True)
class _Evidence:
    """Raw evidence ready to select, with its check unless the request failed."""

    raw: financial_acquisitions.RawFinancialAcquisition
    freshness: financial_acquisitions.FinancialAcquisitionFreshness | None


class FinancialAcquisitionSynchronizer:
    """Select one category without composing or activating memo preparation.

    Same-job selections remain pinned. Cross-job reuse requires a compatible,
    successfully checked category within the saved policy window. All provider
    calls occur after read sessions close; the final clone/selection is atomic.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        provider_session: ProviderSession,
        lock_factory: LockFactory,
        now: Clock,
    ) -> None:
        self._sessions = session_factory
        self._providers = provider_session
        self._locks = lock_factory
        self._now = now

    @classmethod
    def from_runtime(
        cls, session_factory: async_sessionmaker[AsyncSession], redis: Redis
    ) -> "FinancialAcquisitionSynchronizer":
        """Compose the callable memo path with uncached HTTP and category locks."""

        @asynccontextmanager
        async def providers():
            async with httpx.AsyncClient() as client:
                yield resolver.ProviderResolver.for_acquisition(
                    settings.provider_identity, settings, client
                )

        return cls(
            session_factory=session_factory,
            provider_session=providers,
            lock_factory=lambda key: redis.lock(f"memo_acquisition:{key}", timeout=300),
            now=lambda: datetime.now(timezone.utc),
        )

    @overload
    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Literal[Category.STATEMENTS],
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.StatementsMemoAcquisition: ...

    @overload
    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Literal[Category.QUOTE],
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.QuoteMemoAcquisition: ...

    @overload
    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Literal[Category.PEERS],
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.PeerSetMemoAcquisition: ...

    @overload
    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Literal[Category.TTM],
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.TtmMemoAcquisition: ...

    @overload
    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Category | str,
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.MemoAcquisition: ...

    async def acquire_and_select(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: Category | str,
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
        symbol: str | None = None,
    ) -> financial_acquisitions.MemoAcquisition:
        """Recover pinned evidence or acquire one requested category and select it.

        A TTM company must already be requested for the job.
        """
        request = await self._request_for(
            research_job_id,
            user_id,
            Category(category),
            symbol,
            request_budget=request_budget,
            deadline=deadline,
        )
        async with self._locks(request.lock_key):
            if (pinned := await self._pinned_selection(request)) is not None:
                return pinned
            previous = await self._previous_check(request)
            evidence = self._fresh_clone(request, previous) or await self._fetch(
                request, previous.freshness
            )
            return await self._save_selection(request, evidence)

    async def _request_for(
        self,
        job_id: UUID,
        user_id: UUID,
        category: Category,
        symbol: str | None,
        *,
        request_budget: budget_adapter.ProviderRequestBudget,
        deadline: FinancialPreparationDeadline,
    ) -> _CategoryRequest:
        """Load the owned subject and saved policy, then validate the company."""
        async with self._sessions() as session:
            (
                subject,
                policy,
            ) = await acquisition_reuse.FinancialAcquisitionReuseRepository(
                session
            ).context(job_id, user_id)
        requested_symbol = subject if symbol is None else symbol.strip().upper()
        if not requested_symbol or len(requested_symbol) > 32:
            raise ValueError("Acquisition requires a canonical company symbol")
        if CATEGORY_RULES[category].subject_only and requested_symbol != subject:
            raise ValueError("Category subject does not match the ResearchJob")
        return _CategoryRequest(
            job_id=job_id,
            user_id=user_id,
            category=category,
            scope=fmp.AcquisitionScope(symbol=requested_symbol, country="USA"),
            policy=policy,
            request_budget=request_budget,
            deadline=deadline,
        )

    async def _pinned_selection(
        self, request: _CategoryRequest
    ) -> financial_acquisitions.MemoAcquisition | None:
        """Return this job's saved selection, which redelivery never replaces."""
        async with self._sessions() as session:
            return await acquisition_reuse.FinancialAcquisitionReuseRepository(
                session
            ).get_selected(
                request.job_id, request.user_id, request.category, request.scope.symbol
            )

    async def _previous_check(self, request: _CategoryRequest) -> _PreviousCheck:
        """Admit new work for an open outcome, then read the latest prior check."""
        async with self._sessions() as session:
            repo = acquisition_reuse.FinancialAcquisitionReuseRepository(session)
            await repo.require_active(
                request.job_id, request.user_id, require_open_outcome=True
            )
            if not request.rules.reusable:
                return _PreviousCheck(
                    reusable=None,
                    freshness=await repo.latest_freshness(
                        request.category,
                        request.scope.symbol,
                        settings.provider_identity,
                    ),
                )
            async for candidate in repo.candidates(
                request.category, request.scope.symbol, settings.provider_identity
            ):
                if _interpreter().can_reuse_memo_category(
                    request.scope, _raw(candidate), request.policy
                ):
                    return _PreviousCheck(
                        reusable=candidate, freshness=candidate.freshness
                    )
            return _PreviousCheck(reusable=None, freshness=None)

    def _fresh_clone(
        self, request: _CategoryRequest, previous: _PreviousCheck
    ) -> _Evidence | None:
        """Clone a reusable selection still inside its window, keeping its check."""
        candidate = previous.reusable
        if candidate is None or candidate.freshness is None:
            return None
        check = candidate.freshness
        if not _is_fresh(
            check, self._now(), request.rules.max_age_seconds(request.policy)
        ):
            return None
        return _Evidence(
            raw=_clone(candidate),
            freshness=check.model_copy(
                update={
                    "id": uuid4(),
                    "source_check_id": check.source_check_id or check.id,
                }
            ),
        )

    async def _fetch(
        self,
        request: _CategoryRequest,
        before: financial_acquisitions.FinancialAcquisitionFreshness | None,
    ) -> _Evidence:
        """Request the category from the provider and record a new check."""
        verify_open = partial(
            self._verify_outcome_open, request.job_id, request.user_id, request.deadline
        )
        async with self._providers() as provider:
            with (
                request.request_budget.check_later_attempts(verify_open),
                request.deadline.provider(request.category),
            ):
                raw = await provider.acquire_memo_category(
                    request.category,
                    request.scope,
                    request.policy,
                    request_budget=request.request_budget,
                    allow_unavailable=True,
                )
        if _request_failed(raw):
            return _Evidence(raw=raw, freshness=None)
        interpreter = _interpreter()
        if not interpreter.can_reuse_memo_category(request.scope, raw, request.policy):
            raise ValueError(
                "Provider returned incompatible financial acquisition evidence"
            )
        return _Evidence(
            raw=raw, freshness=_freshness(raw, interpreter, self._now(), before)
        )

    async def _save_selection(
        self, request: _CategoryRequest, evidence: _Evidence
    ) -> financial_acquisitions.MemoAcquisition:
        """Select the evidence atomically while the job's outcome is still open."""
        async with self._sessions() as session, session.begin():
            return await acquisition_reuse.FinancialAcquisitionReuseRepository(
                session
            ).save(
                job_id=request.job_id,
                user_id=request.user_id,
                symbol=request.scope.symbol,
                evidence=evidence.raw,
                freshness=evidence.freshness,
                validate_payloads=partial(
                    _interpreter().validate_memo_payloads,
                    request.category,
                    policy=request.policy,
                ),
            )

    async def _verify_outcome_open(
        self, job_id: UUID, user_id: UUID, deadline: FinancialPreparationDeadline
    ) -> None:
        """Keep any timeout in retry admission on the local side of the deadline."""
        try:
            with deadline.acquisition():
                async with self._sessions() as session:
                    await acquisition_reuse.FinancialAcquisitionReuseRepository(
                        session
                    ).require_active(job_id, user_id, require_open_outcome=True)
        except TimeoutError as error:
            raise RuntimeError("Financial request admission timed out") from error


def _interpreter() -> fmp.FMPProvider:
    """Resolve the configured provider's pure compatibility and payload checks."""
    return resolver.ProviderResolver.for_payloads(settings.provider_identity)


def _request_failed(evidence: financial_acquisitions.RawFinancialAcquisition) -> bool:
    """Return whether an optional category recorded a failed provider request."""
    match evidence:
        case (
            financial_acquisitions.RawStatementsAcquisition()
            | financial_acquisitions.RawQuoteAcquisition()
        ):
            return False
        case financial_acquisitions.RawPeerSetAcquisition(peer_set_failure=failure):
            return failure is not None
        case financial_acquisitions.RawTtmAcquisition(ttm=ttm):
            return ttm.status == financial_payloads.TtmAcquisitionStatus.REQUEST_FAILED
        case _:
            assert_never(evidence)


def _raw(
    saved: financial_acquisitions.MemoAcquisition,
) -> financial_acquisitions.RawFinancialAcquisition:
    """Present saved evidence for provider compatibility checks."""
    match saved:
        case financial_acquisitions.StatementsMemoAcquisition(payloads=payloads):
            return financial_acquisitions.RawStatementsAcquisition(payloads=payloads)
        case financial_acquisitions.QuoteMemoAcquisition(payload=payload):
            return financial_acquisitions.RawQuoteAcquisition(payload=payload)
        case financial_acquisitions.PeerSetMemoAcquisition(
            peer_set=peer_set, peer_set_failure=failure
        ):
            return financial_acquisitions.RawPeerSetAcquisition(
                peer_set=peer_set, peer_set_failure=failure
            )
        case financial_acquisitions.TtmMemoAcquisition(ttm=ttm):
            return financial_acquisitions.RawTtmAcquisition(ttm=ttm)
        case _:
            assert_never(saved)


def _clone(
    saved: financial_acquisitions.MemoAcquisition,
) -> financial_acquisitions.RawFinancialAcquisition:
    """Copy raw provenance without replacing original request/observation times."""
    match saved:
        case financial_acquisitions.StatementsMemoAcquisition(payloads=payloads):
            return financial_acquisitions.RawStatementsAcquisition(
                payloads=tuple(_clone_payload(payload) for payload in payloads)
            )
        case financial_acquisitions.QuoteMemoAcquisition(payload=payload):
            return financial_acquisitions.RawQuoteAcquisition(
                payload=_clone_payload(payload)
            )
        case financial_acquisitions.PeerSetMemoAcquisition(
            peer_set=peer_set, peer_set_failure=failure
        ):
            if peer_set is None:
                return financial_acquisitions.RawPeerSetAcquisition(
                    peer_set_failure=failure
                )
            return financial_acquisitions.RawPeerSetAcquisition(
                peer_set=financial_payloads.RawPeerSetPayload(
                    **peer_set.model_dump(
                        exclude={"id", "research_job_id", "source_peer_set_id"}
                    ),
                    source_peer_set_id=peer_set.source_peer_set_id or peer_set.id,
                )
            )
        case financial_acquisitions.TtmMemoAcquisition(ttm=ttm):
            return financial_acquisitions.RawTtmAcquisition(
                ttm=financial_payloads.RawTtmSnapshot(
                    **ttm.model_dump(
                        exclude={"id", "research_job_id", "source_ttm_snapshot_id"}
                    ),
                    source_ttm_snapshot_id=ttm.source_ttm_snapshot_id or ttm.id,
                )
            )
        case _:
            assert_never(saved)


def _clone_payload(
    payload: financial_payloads.DurableProviderPayload,
) -> financial_payloads.RawProviderPayload:
    return financial_payloads.RawProviderPayload(
        **payload.model_dump(
            exclude={"id", "research_job_id", "source_provider_payload_id"}
        ),
        source_provider_payload_id=payload.source_provider_payload_id or payload.id,
    )


def _is_fresh(
    check: financial_acquisitions.FinancialAcquisitionFreshness,
    now: datetime,
    maximum_age: int,
) -> bool:
    """Return whether the check is inside the category's saved policy window."""
    age = (now - check.checked_at).total_seconds()
    return 0 <= age < maximum_age


def _freshness(
    evidence: financial_acquisitions.RawFinancialAcquisition,
    provider: fmp.FMPProvider,
    checked_at: datetime,
    before: financial_acquisitions.FinancialAcquisitionFreshness | None,
) -> financial_acquisitions.FinancialAcquisitionFreshness:
    # Source timestamps and local Bronze identities do not define content changes.
    match evidence:
        case financial_acquisitions.RawStatementsAcquisition(payloads=payloads) if (
            payloads
        ):
            content = _payload_content(payloads)
        case financial_acquisitions.RawQuoteAcquisition(payload=payload):
            content = _payload_content((payload,))
        case financial_acquisitions.RawPeerSetAcquisition(peer_set=peer_set) if (
            peer_set is not None
        ):
            content = peer_set.raw_data
        case financial_acquisitions.RawTtmAcquisition(ttm=ttm):
            content = ttm.raw_data
        case (
            financial_acquisitions.RawStatementsAcquisition()
            | financial_acquisitions.RawPeerSetAcquisition()
        ):
            raise ValueError("Missing acquisition response")
        case _:
            assert_never(evidence)
    digest = hashlib.sha256(
        json.dumps(
            content, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    periods = provider.memo_reporting_periods(evidence)
    return financial_acquisitions.FinancialAcquisitionFreshness(
        id=uuid4(),
        checked_at=checked_at,
        content_digest=digest,
        content_changed_at=before.content_changed_at
        if before is not None and before.content_digest == digest
        else checked_at,
        reporting_periods=periods,
        reporting_period_changed_at=(
            before.reporting_period_changed_at
            if before is not None and before.reporting_periods == periods
            else checked_at
            if periods
            else None
        ),
        # Still recorded with each check (the schema is frozen), although no
        # freshness rule reads it.
        latest_filing_at=provider.memo_latest_filing_at(evidence),
    )


def _payload_content(
    payloads: tuple[financial_payloads.RawProviderPayload, ...],
) -> list[dict[str, object]]:
    return sorted(
        [
            {
                "dataset": payload.dataset,
                "raw_data": payload.raw_data,
            }
            for payload in payloads
        ],
        key=lambda item: json.dumps(item, sort_keys=True),
    )
