"""Prepare a job's optional financial evidence and publish its outcome.

prepare_financial_evidence is the stage entry point. Under a per-job Redis lock,
FinancialPreparationService acquires and saves the job's selections, then
publishes the Financial Analysis Set or records a qualifying unavailability.
Publication interprets the saved selections without invoking providers.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from functools import cache, partial
from types import TracebackType
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import LockNotOwnedError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.settings import settings
from app.domain.financial_acquisitions import FinancialAcquisitionCategory as Category
from app.domain import (
    financial_acquisitions,
    financial_analysis_sets,
    financial_payloads,
)
from app.domain.financial_analysis import cash_flow, income, peers as peer_analysis
from app.domain.standardized_facts import memo, ttm
from app.external_apis.adapters import request_budget, resolver
from app.services.research_jobs.financial_evidence.acquisition_sync import (
    FinancialAcquisitionSynchronizer,
    FinancialPreparationDeadline,
)
from database.crud.financial import (
    acquisition_reuse,
    acquisitions,
    analysis_sets,
    availability,
    standardized_ttm_snapshots,
)


logger = logging.getLogger(__name__)
# One client per process, built on first use so importing builds none.
redis_client = cache(lambda: Redis.from_url(settings.broker_url))


async def prepare_financial_evidence(
    job_id: UUID, user_id: UUID, *, session_factory: async_sessionmaker[AsyncSession]
) -> (
    financial_analysis_sets.FinancialAnalysisSet
    | financial_acquisitions.FinancialUnavailable
):
    """Recover or select the final financial outcome for an optional memo."""
    return await FinancialPreparationService(
        session_factory=session_factory,
        synchronizer=FinancialAcquisitionSynchronizer.from_runtime(
            session_factory, redis_client()
        ),
    ).prepare_availability(
        job_id,
        user_id,
        # Allow the final database write and lock release after an FMP deadline.
        lock_job=lambda timeout: redis_client().lock(
            f"memo_financial_preparation:{job_id}", timeout=timeout + 30
        ),
    )


class _JobLock:
    """Hold a per-job lock, tolerating a lease that expired before release."""

    def __init__(self, lock: AbstractAsyncContextManager[object], job_id: UUID) -> None:
        self._lock = lock
        self._job_id = job_id

    async def __aenter__(self) -> None:
        await self._lock.__aenter__()

    async def __aexit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        try:
            return await self._lock.__aexit__(error_type, error, traceback)
        except LockNotOwnedError:
            # The job row serializes final writes after the lease expires. A normal
            # exit already has its durable result, and a failed exit keeps its error.
            logger.warning(
                "ResearchJob %s financial preparation lock expired before release",
                self._job_id,
            )
            return None


class FinancialPreparationService:
    """Acquire exact financial inputs and resolve final optional availability."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        synchronizer: FinancialAcquisitionSynchronizer,
    ) -> None:
        self._sessions = session_factory
        self._synchronizer = synchronizer

    async def prepare_availability(
        self,
        job_id: UUID,
        user_id: UUID,
        *,
        lock_job: Callable[[float], AbstractAsyncContextManager[object]],
    ) -> (
        financial_analysis_sets.FinancialAnalysisSet
        | financial_acquisitions.FinancialUnavailable
    ):
        """Recover or select final optional financial evidence for an owned job.

        The per-job lock spans acquisition and publication or unavailability.
        Sessions are short-lived, including the policy and both recovery reads.
        """
        saved = await self._get_availability(job_id, user_id)
        if saved is not None:
            return saved

        started_at = asyncio.get_running_loop().time()
        timeout = asyncio.timeout_at(
            started_at
            + financial_acquisitions.FinancialAcquisitionPolicy().timeout_seconds
        )
        deadline = FinancialPreparationDeadline(timeout)
        # The lock is taken within the deadline but held through finalisation.
        async with AsyncExitStack() as held:
            try:
                async with timeout:
                    policy = await self._pin_policy(
                        job_id, user_id, started_at, timeout
                    )
                    await held.enter_async_context(
                        _JobLock(lock_job(policy.timeout_seconds), job_id)
                    )
                    saved = await self._get_availability(job_id, user_id)
                    if saved is not None:
                        return saved
                    await self._acquire(job_id, user_id, policy, deadline)
            except financial_acquisitions.FinancialOutcomeAlreadySelected:
                saved = await self._get_availability(job_id, user_id)
                if saved is None:
                    raise ValueError("Selected financial outcome disappeared")
                return saved
            except financial_acquisitions.FinancialEvidenceUnavailable as error:
                failure = error.failure
            except TimeoutError:
                category = deadline.provider_timeout
                if category is None:
                    raise
                failure = financial_acquisitions.FinancialAvailabilityFailure(
                    financial_acquisitions.FinancialUnavailableReason.PROVIDER_DEADLINE,
                    category,
                )
            else:
                return await publish_or_recover_analysis_set(
                    self._sessions, job_id, user_id
                )

            return await self._record_unavailable(job_id, user_id, failure)

    async def _pin_policy(
        self,
        job_id: UUID,
        user_id: UUID,
        started_at: float,
        timeout: asyncio.Timeout,
    ) -> financial_acquisitions.FinancialAcquisitionPolicy:
        """Pin or recover the job's policy and reschedule to its saved timeout."""
        async with self._sessions() as session, session.begin():
            repository = acquisitions.FinancialAcquisitionRepository(session)
            saved = await repository.get_for_research_job(job_id, user_id)
            if saved is not None:
                # A saved policy also bounds the wait for the job row lock.
                timeout.reschedule(started_at + saved.policy.timeout_seconds)
            saved = await repository.pin_policy(job_id, user_id)
        timeout.reschedule(started_at + saved.policy.timeout_seconds)
        return saved.policy

    async def _get_availability(
        self, job_id: UUID, user_id: UUID
    ) -> (
        financial_analysis_sets.FinancialAnalysisSet
        | financial_acquisitions.FinancialUnavailable
        | None
    ):
        async with self._sessions() as session:
            return await availability.FinancialAvailabilityRepository(
                session
            ).get_for_research_job(job_id, user_id)

    async def _record_unavailable(
        self,
        job_id: UUID,
        user_id: UUID,
        failure: financial_acquisitions.FinancialAvailabilityFailure,
    ) -> (
        financial_analysis_sets.FinancialAnalysisSet
        | financial_acquisitions.FinancialUnavailable
    ):
        async with self._sessions() as session, session.begin():
            saved = await availability.FinancialAvailabilityRepository(
                session
            ).record_unavailable(job_id, user_id, failure)
        if isinstance(saved, financial_acquisitions.FinancialUnavailable):
            logger.warning(
                "ResearchJob %s financial evidence unavailable (category=%s, reason=%s, HTTP status=%s)",
                job_id,
                saved.failure.category,
                saved.reason,
                saved.failure.http_status,
            )
        return saved

    async def _acquire(
        self,
        job_id: UUID,
        user_id: UUID,
        policy: financial_acquisitions.FinancialAcquisitionPolicy,
        deadline: FinancialPreparationDeadline,
    ) -> None:
        """Acquire and save every category; publication builds the set from them."""
        select = partial(
            self._synchronizer.acquire_and_select,
            job_id,
            user_id,
            request_budget=request_budget.ProviderRequestBudget(
                max_requests=policy.max_requests,
                max_concurrency=policy.max_concurrency,
            ),
            deadline=deadline,
        )

        async def acquire[T](selection: Awaitable[T]) -> T:
            with deadline.acquisition():
                return await selection

        statements = await acquire(select(Category.STATEMENTS))
        quote = await acquire(select(Category.QUOTE))
        _require_subject_coverage(statements, quote, policy)
        peers = await acquire(select(Category.PEERS))
        symbols = ttm_company_symbols(statements.symbol, peers.peer_set)
        await self._request_ttm(job_id, user_id, symbols)
        await _acquire_ttm(
            symbols,
            policy.max_concurrency,
            lambda symbol: acquire(
                select(
                    Category.TTM,
                    symbol=symbol,
                )
            ),
        )
        await self._require_still_active(job_id, user_id)

    async def _request_ttm(
        self, job_id: UUID, user_id: UUID, symbols: Sequence[str]
    ) -> None:
        async with self._sessions() as session, session.begin():
            await acquisition_reuse.FinancialAcquisitionReuseRepository(
                session
            ).request_ttm_companies(job_id, user_id, symbols, require_open_outcome=True)

    async def _require_still_active(self, job_id: UUID, user_id: UUID) -> None:
        async with self._sessions() as session:
            await acquisition_reuse.FinancialAcquisitionReuseRepository(
                session
            ).require_active(job_id, user_id, require_open_outcome=True)


def _require_subject_coverage(
    statements: financial_acquisitions.StatementsMemoAcquisition,
    quote: financial_acquisitions.QuoteMemoAcquisition,
    policy: financial_acquisitions.FinancialAcquisitionPolicy,
) -> None:
    """Raise MISSING_COVERAGE when the subject's statements share no period.

    Missing coverage for the subject is a qualifying unavailability; any other
    inconsistency is left for publication to reject.
    """
    financial_drafts = tuple(
        resolver.ProviderResolver.for_payloads(
            statements.payloads[0].provider
        ).interpret_memo_statements(
            statements.payloads, annual_observations=policy.annual_observations
        )
    )
    quote_symbol = (
        resolver.ProviderResolver.for_payloads(quote.payloads[0].provider)
        .interpret_quote(quote.payloads)
        .symbol
    )
    if all(
        draft.symbol == quote_symbol for draft in financial_drafts
    ) and not memo.has_matching_statement_period(financial_drafts):
        raise financial_acquisitions.FinancialEvidenceUnavailable(
            financial_acquisitions.FinancialAvailabilityFailure(
                financial_acquisitions.FinancialUnavailableReason.MISSING_COVERAGE,
                Category.STATEMENTS,
            )
        )


async def _acquire_ttm(
    symbols: Sequence[str],
    max_concurrency: int,
    acquire_one: Callable[[str], Awaitable[object]],
) -> None:
    """Acquire each company's TTM; the fixed worker pool bounds scheduling too."""
    pending = iter(symbols)

    async def worker() -> None:
        for symbol in pending:
            await acquire_one(symbol)

    try:
        async with asyncio.TaskGroup() as tasks:
            for _ in range(min(max_concurrency, len(symbols))):
                tasks.create_task(worker())
    except* financial_acquisitions.FinancialOutcomeAlreadySelected:
        raise financial_acquisitions.FinancialOutcomeAlreadySelected from None


def ttm_company_symbols(
    subject: str, peer_set: financial_payloads.DurablePeerSetPayload | None
) -> tuple[str, ...]:
    """Return the TTM companies to request: the subject, then each Peer Set request.

    Symbols are ordered and de-duplicated. Preparation requests these companies,
    and publication rejects any other selected set.
    """
    peers = _interpret_peer_set(peer_set)
    return tuple(dict.fromkeys((subject, *(peers.request_symbols if peers else ()))))


def _interpret_peer_set(
    payload: financial_payloads.DurablePeerSetPayload | None,
) -> financial_payloads.PeerSet | None:
    if payload is None:
        return None
    return resolver.ProviderResolver.for_payloads(payload.provider).interpret_peer_set(
        payload
    )


def _interpret_selections(
    sources: financial_analysis_sets.FinancialAnalysisSources,
) -> financial_analysis_sets.FinancialPreparation:
    """Interpret a job's saved financial selections for publication.

    The published set is built only from this interpretation. Acquisition also
    interprets the subject's statements and quote in _require_subject_coverage,
    as an early coverage gate, and ttm_company_symbols interprets the Peer Set to
    choose TTM requests. TTM requests must cover exactly the subject, taken from
    the selected statements, and every Peer Set request symbol.
    """
    selected = sources.selections
    if selected.statement_history is None or selected.quote is None:
        raise ValueError("Selected financial inputs are incomplete")
    statements = tuple(
        item
        for item in sources.payloads
        if item.id in selected.statement_history.payload_ids
    )
    quotes = tuple(
        item for item in sources.payloads if item.id in selected.quote.payload_ids
    )
    subject = statements[0].symbol if statements else None
    if subject is None or any(item.symbol != subject for item in statements):
        raise ValueError("Selected statements must identify one subject company")
    inputs = memo.MemoFactInputs(
        financial_drafts=tuple(
            resolver.ProviderResolver.for_payloads(
                statements[0].provider
            ).interpret_memo_statements(
                statements, annual_observations=selected.policy.annual_observations
            )
        ),
        quote=resolver.ProviderResolver.for_payloads(
            quotes[0].provider
        ).interpret_quote(quotes),
    )
    peer_set = _interpret_peer_set(selected.peer_set)
    expected = set(ttm_company_symbols(subject, selected.peer_set))
    requested = {item.symbol for item in selected.ttm_companies}
    if requested != expected:
        raise ValueError(
            "Selected TTM requests differ from the subject and Peer Set: "
            f"missing {sorted(expected - requested)}, "
            f"unexpected {sorted(requested - expected)}"
        )
    drafts = []
    for company in selected.ttm_companies:
        if company.outcome is None:
            raise ValueError("Selected TTM outcome is unfinished")
        drafts.extend(
            resolver.ProviderResolver.for_payloads(
                company.outcome.provider
            ).interpret_ttm(company.outcome)
        )
    return financial_analysis_sets.FinancialPreparation(
        selections=selected,
        inputs=inputs,
        peer_set=peer_set,
        ttm_snapshots=tuple(drafts),
    )


async def publish_or_recover_analysis_set(
    sessions: async_sessionmaker[AsyncSession], job_id: UUID, user_id: UUID
) -> (
    financial_analysis_sets.FinancialAnalysisSet
    | financial_acquisitions.FinancialUnavailable
):
    """Publish the job's selected evidence once, or return the outcome that won.

    No HTTP, model, graph, Silver statement selection or live acquisition runs.
    Retries recover saved versions without recalculating historical formulas.
    Silver TTM interpretations and Gold readiness commit in one transaction.
    """
    async with sessions() as session, session.begin():
        repository = analysis_sets.FinancialAnalysisSetRepository(session)
        await repository.lock_owned_job(job_id, user_id)
        existing = await availability.FinancialAvailabilityRepository(
            session
        ).get_for_research_job(job_id, user_id)
        if existing is not None:
            return existing
        sources = await repository.get_sources(job_id, user_id)
        preparation = _interpret_selections(sources)
        ttm_repository = standardized_ttm_snapshots.SilverTtmSnapshotRepository(session)
        snapshots = tuple(
            [
                await ttm_repository.save(job_id, draft)
                for draft in preparation.ttm_snapshots
            ]
        )
        comparison = None
        if preparation.peer_set is not None and sources.selections.peer_set is not None:
            comparison = peer_analysis.compare_peer_ttm(
                financial_payloads.SavedPeerSet(
                    evidence=sources.selections.peer_set,
                    peer_set=preparation.peer_set,
                ),
                snapshots,
            )
        content = financial_analysis_sets.FinancialAnalysisContent(
            sources=sources,
            preparation=preparation,
            ttm_snapshots=snapshots,
            calculations=(
                *income.analyze_income_history(preparation.inputs.financial_drafts),
                *cash_flow.analyze_cash_flow_history(
                    preparation.inputs.financial_drafts
                ),
            ),
            peer_comparison=comparison,
            gaps=_analysis_gaps(preparation, snapshots),
        )
        return await repository.publish(job_id, user_id, content)


def _analysis_gaps(
    preparation: financial_analysis_sets.FinancialPreparation,
    snapshots: Sequence[ttm.SavedTtmFactSnapshot],
) -> tuple[str, ...]:
    """Name each calculation, Peer Set, and TTM gap once, in discovery order."""
    return tuple(
        dict.fromkeys(
            (
                *(item.reason for item in preparation.inputs.calculation_gaps),
                *(
                    ("peer_set_request_failed",)
                    if preparation.selections.peer_set_failure
                    else ()
                ),
                *(
                    f"ttm:{item.symbol}:{item.unavailable_reason}"
                    for item in snapshots
                    if item.unavailable_reason
                ),
            )
        )
    )
