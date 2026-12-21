"""Atomic memo evidence cloning, owned selection and independent freshness reads."""

from collections.abc import AsyncIterator, Callable, Sequence
from typing import assert_never
from uuid import UUID

from sqlalchemy import ColumnElement, false, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory as Category,
    FinancialAcquisitionFreshness,
    FinancialAcquisitionPolicy,
    FinancialOutcomeAlreadySelected,
    MemoAcquisition,
    PeerSetMemoAcquisition,
    QuoteMemoAcquisition,
    RawFinancialAcquisition,
    RawPeerSetAcquisition,
    RawQuoteAcquisition,
    RawStatementsAcquisition,
    RawTtmAcquisition,
    StatementsMemoAcquisition,
    TtmMemoAcquisition,
)
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    RawProviderPayload,
)
from database.financial.provider_payloads import BronzeProviderPayload
from database.financial.acquisition_checks import FinancialAcquisitionCheck
from database.research_jobs.models import ResearchJob, Status
from database.crud.financial.peer_sets import BronzePeerSetRepository
from database.crud.financial.provider_ttm_snapshots import BronzeTtmSnapshotRepository
from database.crud.financial.acquisitions import FinancialAcquisitionRepository
from database.financial.analysis_sets import GoldFinancialAnalysisSet
from database.financial.unavailability import FinancialUnavailability


class FinancialAcquisitionReuseRepository:
    """Caller-committed reads and writes; public evidence can cross job ownership."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._selections = FinancialAcquisitionRepository(session)

    async def context(
        self, job_id: UUID, user_id: UUID
    ) -> tuple[str, FinancialAcquisitionPolicy]:
        """Resolve the owned subject and saved policy before any provider request."""
        job = await self._job(job_id, user_id)
        state = await self._selections.get_for_research_job(job_id, user_id)
        if state is None:
            raise ValueError("Pin financial acquisition policy before acquisition")
        return job.ticker.strip().upper(), state.policy

    async def require_active(
        self, job_id: UUID, user_id: UUID, *, require_open_outcome: bool = False
    ) -> None:
        """Check owned lifecycle and optional request admission in a single read."""
        outcome_selected: ColumnElement[bool] = false()
        if require_open_outcome:
            outcome_selected = (
                select(FinancialUnavailability.research_job_id)
                .where(FinancialUnavailability.research_job_id == ResearchJob.id)
                .exists()
                | select(GoldFinancialAnalysisSet.research_job_id)
                .where(GoldFinancialAnalysisSet.research_job_id == ResearchJob.id)
                .exists()
            )
        row = (
            await self._session.execute(
                select(ResearchJob.status, outcome_selected).where(
                    ResearchJob.id == job_id, ResearchJob.user_id == user_id
                )
            )
        ).one_or_none()
        if row is None:
            raise ValueError("ResearchJob does not exist for this user")
        status, selected = row
        if selected:
            raise FinancialOutcomeAlreadySelected
        if status not in Status.ACTIVE:
            raise ValueError("New acquisition selections require an active ResearchJob")

    async def get_selected(
        self, job_id: UUID, user_id: UUID, category: Category, symbol: str
    ) -> MemoAcquisition | None:
        """Read the exact pinned selection, including historical unknown check metadata."""
        state = await self._selections.get_for_research_job(job_id, user_id)
        if state is None:
            return None
        match category:
            case Category.STATEMENTS:
                if state.statement_history is None:
                    return None
                return StatementsMemoAcquisition(
                    research_job_id=job_id,
                    symbol=symbol,
                    payloads=await self._payloads(state.statement_history.payload_ids),
                    freshness=await self._check(job_id, category, symbol),
                )
            case Category.QUOTE:
                if state.quote is None:
                    return None
                (payload,) = await self._payloads(state.quote.payload_ids)
                return QuoteMemoAcquisition(
                    research_job_id=job_id,
                    symbol=symbol,
                    payload=payload,
                    freshness=await self._check(job_id, category, symbol),
                )
            case Category.PEERS:
                if state.peer_set is None and state.peer_set_failure is None:
                    return None
                return PeerSetMemoAcquisition(
                    research_job_id=job_id,
                    symbol=symbol,
                    peer_set=state.peer_set,
                    peer_set_failure=state.peer_set_failure,
                    freshness=await self._check(job_id, category, symbol),
                )
            case Category.TTM:
                company = next(
                    (item for item in state.ttm_companies if item.symbol == symbol),
                    None,
                )
                if company is None or company.outcome is None:
                    return None
                return TtmMemoAcquisition(
                    research_job_id=job_id,
                    symbol=symbol,
                    ttm=company.outcome,
                    freshness=await self._check(job_id, category, symbol),
                )
            case _:
                assert_never(category)

    async def candidates(
        self, category: Category, symbol: str, provider: ProviderIdentity
    ) -> AsyncIterator[MemoAcquisition]:
        """Page checked selections, letting callers stop at the first compatible one."""
        offset = 0
        while True:
            rows = (
                await self._session.execute(
                    select(
                        FinancialAcquisitionCheck.research_job_id, ResearchJob.user_id
                    )
                    .join(
                        ResearchJob,
                        ResearchJob.id == FinancialAcquisitionCheck.research_job_id,
                    )
                    .where(
                        FinancialAcquisitionCheck.category == category,
                        FinancialAcquisitionCheck.symbol == symbol,
                        FinancialAcquisitionCheck.provider == provider,
                    )
                    .order_by(
                        FinancialAcquisitionCheck.checked_at.desc(),
                        FinancialAcquisitionCheck.id,
                    )
                    .limit(20)
                    .offset(offset)
                )
            ).all()
            for job_id, user_id in rows:
                saved = await self.get_selected(job_id, user_id, category, symbol)
                if saved is not None:
                    yield saved
            if len(rows) < 20:
                return
            offset += len(rows)

    async def latest_freshness(
        self, category: Category, symbol: str, provider: ProviderIdentity
    ) -> FinancialAcquisitionFreshness | None:
        """Read only latest check metadata when evidence itself cannot be reused."""
        row = await self._session.scalar(
            select(FinancialAcquisitionCheck)
            .where(
                FinancialAcquisitionCheck.category == category,
                FinancialAcquisitionCheck.symbol == symbol,
                FinancialAcquisitionCheck.provider == provider,
            )
            .order_by(
                FinancialAcquisitionCheck.checked_at.desc(),
                FinancialAcquisitionCheck.id,
            )
            .limit(1)
        )
        return (
            None if row is None else FinancialAcquisitionFreshness.model_validate(row)
        )

    async def save(
        self,
        *,
        job_id: UUID,
        user_id: UUID,
        symbol: str,
        evidence: RawFinancialAcquisition,
        freshness: FinancialAcquisitionFreshness | None,
        validate_payloads: Callable[[tuple[DurableProviderPayload, ...]], None],
    ) -> MemoAcquisition:
        """Select evidence atomically under the lock used to finalise availability.

        A TTM company must already be requested for the job.
        """
        category = evidence.category
        await self._job(job_id, user_id, lock=True)
        await self.require_active(job_id, user_id, require_open_outcome=True)
        existing = await self.get_selected(job_id, user_id, category, symbol)
        if existing is not None:
            return existing
        match evidence:
            case RawStatementsAcquisition(payloads=payloads):
                rows = await self._add_payloads(payloads, job_id, validate_payloads)
                await self._selections.select_statement_history(
                    job_id, user_id, [row.id for row in rows]
                )
                provider = payloads[0].provider if payloads else None
            case RawQuoteAcquisition(payload=payload):
                (row,) = await self._add_payloads((payload,), job_id, validate_payloads)
                await self._selections.select_quote(job_id, user_id, row.id)
                provider = payload.provider
            case RawPeerSetAcquisition(peer_set_failure=failure) if failure is not None:
                await self._selections.select_peer_set_failure(job_id, user_id, failure)
                saved = await self.get_selected(job_id, user_id, category, symbol)
                if saved is None:
                    raise ValueError("Peer Set failure was not selected")
                return saved
            case RawPeerSetAcquisition(peer_set=peer_set):
                if peer_set is None:
                    raise ValueError("Missing Peer Set response")
                saved_peers = await BronzePeerSetRepository(
                    self._session
                ).save_for_research_job(job_id, peer_set)
                await self._selections.select_peer_set(job_id, user_id, saved_peers.id)
                provider = peer_set.provider
            case RawTtmAcquisition(ttm=ttm):
                saved_ttm = await BronzeTtmSnapshotRepository(self._session).save(
                    job_id, ttm
                )
                await self._selections.select_ttm_outcome(
                    job_id, user_id, symbol, saved_ttm.id
                )
                provider = ttm.provider
            case _:
                assert_never(evidence)
        if freshness is not None:
            self._session.add(
                FinancialAcquisitionCheck(
                    research_job_id=job_id,
                    category=category,
                    symbol=symbol,
                    provider=provider,
                    **freshness.model_dump(),
                )
            )
            await self._session.flush()
        saved = await self.get_selected(job_id, user_id, category, symbol)
        if saved is None:
            raise ValueError("Acquisition was not selected")
        return saved

    async def request_ttm_companies(
        self,
        job_id: UUID,
        user_id: UUID,
        symbols: Sequence[str],
        *,
        require_open_outcome: bool = False,
    ) -> None:
        """Record intent under the same job lock that protects final outcomes."""
        if require_open_outcome:
            await self._job(job_id, user_id, lock=True)
            await self.require_active(job_id, user_id, require_open_outcome=True)
        await self._selections.request_ttm_companies(job_id, user_id, symbols)

    async def _check(
        self, job_id: UUID, category: Category, symbol: str
    ) -> FinancialAcquisitionFreshness | None:
        check = await self._session.scalar(
            select(FinancialAcquisitionCheck).where(
                FinancialAcquisitionCheck.research_job_id == job_id,
                FinancialAcquisitionCheck.category == category,
                FinancialAcquisitionCheck.symbol == symbol,
            )
        )
        return (
            None
            if check is None
            else FinancialAcquisitionFreshness.model_validate(check)
        )

    async def _payloads(
        self, payload_ids: Sequence[int]
    ) -> tuple[DurableProviderPayload, ...]:
        rows = await self._session.scalars(
            select(BronzeProviderPayload)
            .where(BronzeProviderPayload.id.in_(payload_ids))
            .order_by(BronzeProviderPayload.id)
        )
        return tuple(DurableProviderPayload.model_validate(row) for row in rows)

    async def _add_payloads(
        self,
        payloads: Sequence[RawProviderPayload],
        job_id: UUID,
        validate_payloads: Callable[[tuple[DurableProviderPayload, ...]], None],
    ) -> list[BronzeProviderPayload]:
        rows = [
            BronzeProviderPayload(research_job_id=job_id, **payload.model_dump())
            for payload in payloads
        ]
        self._session.add_all(rows)
        await self._session.flush()
        validate_payloads(
            tuple(DurableProviderPayload.model_validate(row) for row in rows)
        )
        return rows

    async def _job(
        self, job_id: UUID, user_id: UUID, *, lock: bool = False
    ) -> ResearchJob:
        query = select(ResearchJob).where(
            ResearchJob.id == job_id, ResearchJob.user_id == user_id
        )
        if lock:
            query = query.with_for_update()
        job = await self._session.scalar(
            query.execution_options(populate_existing=True)
        )
        if job is None:
            raise ValueError("ResearchJob does not exist for this user")
        return job
