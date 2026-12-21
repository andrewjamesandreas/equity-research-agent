"""Owned, caller-committed financial acquisition selection and recovery."""

from collections.abc import Sequence
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_acquisitions import (
    FinancialAcquisitionPolicy,
    PeerSetRequestFailure,
    SavedFinancialAcquisitions,
    SavedPeerSetRequestFailure,
    SelectedFinancialPayloads,
    SelectedTtmCompany,
)
from app.domain.financial_payloads import DurablePeerSetPayload, DurableTtmSnapshot
from database.financial.provider_payloads import (
    BronzeProviderPayload,
    BronzeTtmSnapshot,
)
from database.financial.peer_sets import BronzePeerSet
from database.financial.acquisitions import (
    FinancialAcquisition,
    FinancialPayloadSelection,
    FinancialPayloadSelectionMember,
    FinancialTtmSelection,
)
from database.research_jobs.models import ResearchJob, Status


class FinancialAcquisitionRepository:
    """Serialize selection on the owned ResearchJob; never commit internally."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def pin_policy(
        self,
        research_job_id: UUID,
        user_id: UUID,
        policy: FinancialAcquisitionPolicy | None = None,
    ) -> SavedFinancialAcquisitions:
        """Resolve omitted policy under the job lock; reject explicit conflicts."""
        job = await self._owned_job(research_job_id, user_id, lock=True)
        existing = await self._session.get(
            FinancialAcquisition, research_job_id, populate_existing=True
        )
        if existing is not None:
            if policy is not None and existing.policy != policy.model_dump(mode="json"):
                raise ValueError("Acquisition policy conflicts with saved policy")
            return await self._recover(existing)
        self._require_active(job)
        policy = policy or FinancialAcquisitionPolicy()
        row = FinancialAcquisition(
            research_job_id=research_job_id, policy=policy.model_dump(mode="json")
        )
        self._session.add(row)
        await self._session.flush()
        return await self._recover(row)

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> SavedFinancialAcquisitions | None:
        """Return detached state, including for terminal jobs, without new writes."""
        await self._owned_job(research_job_id, user_id)
        row = await self._session.get(
            FinancialAcquisition, research_job_id, populate_existing=True
        )
        return None if row is None else await self._recover(row)

    async def select_statement_history(
        self,
        research_job_id: UUID,
        user_id: UUID,
        payload_ids: Sequence[int],
    ) -> SelectedFinancialPayloads:
        """Select one exact group of already interpreted statement acquisitions."""
        return await self._select_payloads(
            research_job_id, user_id, "statement_history", payload_ids, "financial"
        )

    async def select_quote(
        self, research_job_id: UUID, user_id: UUID, payload_id: int
    ) -> SelectedFinancialPayloads:
        """Select one already validated quote acquisition for this job."""
        return await self._select_payloads(
            research_job_id, user_id, "quote", (payload_id,), "market"
        )

    async def select_peer_set(
        self, research_job_id: UUID, user_id: UUID, peer_set_id: int
    ) -> DurablePeerSetPayload:
        """Retain an exact owned Peer Set, including a successful empty response."""
        job, state = await self._state_for_write(research_job_id, user_id)
        if state.peer_set_failure is not None:
            raise ValueError("Peer Set selection conflicts with saved failure")
        if state.peer_set_id is not None:
            if state.peer_set_id != peer_set_id:
                raise ValueError("Peer Set selection conflicts with saved evidence")
            return await self._peer_set(state.peer_set_id)
        self._require_active(job)
        row = await self._session.get(
            BronzePeerSet, peer_set_id, with_for_update=True, populate_existing=True
        )
        if row is None or row.research_job_id != research_job_id:
            raise ValueError("Selection requires an exact owned Peer Set")
        if row.subject_symbol != job.ticker.strip().upper():
            raise ValueError("Peer Set subject conflicts with ResearchJob")
        state.peer_set_id = peer_set_id
        await self._session.flush()
        return DurablePeerSetPayload.model_validate(row)

    async def select_peer_set_failure(
        self, research_job_id: UUID, user_id: UUID, failure: PeerSetRequestFailure
    ) -> SavedPeerSetRequestFailure:
        """Retain an exhausted optional request failure separately from unfinished work."""
        job, state = await self._state_for_write(research_job_id, user_id)
        if failure.subject_symbol != job.ticker.strip().upper():
            raise ValueError("Peer Set failure subject conflicts with ResearchJob")
        if state.peer_set_id is not None:
            raise ValueError("Peer Set failure conflicts with saved success")
        if state.peer_set_failure is not None:
            existing = SavedPeerSetRequestFailure.model_validate(state.peer_set_failure)
            if existing.model_dump(exclude={"id"}) != failure.model_dump():
                raise ValueError("Peer Set failure conflicts with saved outcome")
            return existing
        self._require_active(job)
        saved = SavedPeerSetRequestFailure(id=uuid4(), **failure.model_dump())
        state.peer_set_failure = saved.model_dump(mode="json")
        await self._session.flush()
        return saved

    async def request_ttm_companies(
        self, research_job_id: UUID, user_id: UUID, symbols: Sequence[str]
    ) -> tuple[SelectedTtmCompany, ...]:
        """Record pending company requests before HTTP work; redelivery reuses IDs."""
        job, state = await self._state_for_write(research_job_id, user_id)
        canonical = sorted({symbol.strip().upper() for symbol in symbols})
        if any(not symbol or len(symbol) > 32 for symbol in canonical):
            raise ValueError("Requested TTM symbols must contain 1 to 32 characters")
        current = {
            company.symbol: company
            for company in await self._ttm_companies(research_job_id)
        }
        new_symbols = set(canonical) - current.keys()
        policy = FinancialAcquisitionPolicy.model_validate(state.policy)
        if len(current) + len(new_symbols) > policy.max_ttm_companies:
            raise ValueError(
                "Requested TTM companies exceed the saved acquisition limit"
            )
        if new_symbols:
            self._require_active(job)
            self._session.add_all(
                [
                    FinancialTtmSelection(
                        research_job_id=research_job_id, symbol=symbol
                    )
                    for symbol in sorted(new_symbols)
                ]
            )
            await self._session.flush()
            current = {
                company.symbol: company
                for company in await self._ttm_companies(research_job_id)
            }
        return tuple(current[symbol] for symbol in canonical)

    async def select_ttm_outcome(
        self, research_job_id: UUID, user_id: UUID, symbol: str, bronze_snapshot_id: int
    ) -> SelectedTtmCompany:
        """Select one final response or exhausted request failure for a requested company."""
        job, _ = await self._state_for_write(research_job_id, user_id)
        symbol = symbol.strip().upper()
        selection = await self._session.scalar(
            select(FinancialTtmSelection)
            .where(
                FinancialTtmSelection.research_job_id == research_job_id,
                FinancialTtmSelection.symbol == symbol,
            )
            .execution_options(populate_existing=True)
        )
        if selection is None:
            raise ValueError(
                "Record the TTM company request before selecting its outcome"
            )
        if selection.bronze_snapshot_id is not None:
            if selection.bronze_snapshot_id != bronze_snapshot_id:
                raise ValueError("TTM outcome conflicts with saved evidence")
        else:
            self._require_active(job)
            source = await self._session.get(
                BronzeTtmSnapshot,
                bronze_snapshot_id,
                with_for_update=True,
                populate_existing=True,
            )
            if source is None or source.research_job_id != research_job_id:
                raise ValueError("Selection requires an exact owned TTM outcome")
            if source.symbol != symbol:
                raise ValueError(
                    "TTM outcome symbol conflicts with the requested company"
                )
            selection.bronze_snapshot_id = bronze_snapshot_id
            await self._session.flush()
        return await self._ttm_company(selection)

    async def _peer_set(self, peer_set_id: int) -> DurablePeerSetPayload:
        source = await self._session.get(
            BronzePeerSet, peer_set_id, populate_existing=True
        )
        if source is None:
            raise ValueError("Selected Peer Set evidence is missing")
        return DurablePeerSetPayload.model_validate(source)

    async def _ttm_company(
        self, selection: FinancialTtmSelection
    ) -> SelectedTtmCompany:
        outcome = None
        if selection.bronze_snapshot_id is not None:
            source = await self._session.get(
                BronzeTtmSnapshot, selection.bronze_snapshot_id, populate_existing=True
            )
            if source is None:
                raise ValueError("Selected TTM evidence is missing")
            outcome = DurableTtmSnapshot.model_validate(source)
        return SelectedTtmCompany(
            id=selection.id, symbol=selection.symbol, outcome=outcome
        )

    async def _ttm_companies(
        self, research_job_id: UUID
    ) -> tuple[SelectedTtmCompany, ...]:
        selections = await self._session.scalars(
            select(FinancialTtmSelection)
            .where(FinancialTtmSelection.research_job_id == research_job_id)
            .order_by(FinancialTtmSelection.symbol)
            .execution_options(populate_existing=True)
        )
        return tuple([await self._ttm_company(selection) for selection in selections])

    async def _select_payloads(
        self,
        research_job_id: UUID,
        user_id: UUID,
        category: str,
        payload_ids: Sequence[int],
        domain: str,
    ) -> SelectedFinancialPayloads:
        job, _ = await self._state_for_write(research_job_id, user_id)
        ids = tuple(sorted(payload_ids))
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("Selection requires distinct nonempty payload identities")
        existing = await self._payload_selection(research_job_id, category)
        if existing is not None:
            if existing.payload_ids != ids:
                raise ValueError("Payload selection conflicts with saved evidence")
            return existing
        self._require_active(job)
        rows = list(
            await self._session.scalars(
                select(BronzeProviderPayload)
                .where(
                    BronzeProviderPayload.id.in_(ids),
                    BronzeProviderPayload.research_job_id == research_job_id,
                )
                .order_by(BronzeProviderPayload.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        if len(rows) != len(ids):
            raise ValueError("Selection requires exact owned Bronze payloads")
        if any(
            row.domain != domain or row.symbol != job.ticker.strip().upper()
            for row in rows
        ):
            raise ValueError("Payload category or subject conflicts with ResearchJob")
        if len({row.provider for row in rows}) != 1:
            raise ValueError("Statement selection requires one provider")
        selection = FinancialPayloadSelection(
            research_job_id=research_job_id, category=category, payload_count=len(ids)
        )
        self._session.add(selection)
        await self._session.flush()
        self._session.add_all(
            [
                FinancialPayloadSelectionMember(
                    selection_id=selection.id,
                    research_job_id=research_job_id,
                    payload_id=payload_id,
                )
                for payload_id in ids
            ]
        )
        await self._session.flush()
        return SelectedFinancialPayloads(id=selection.id, payload_ids=ids)

    async def _payload_selection(
        self, research_job_id: UUID, category: str
    ) -> SelectedFinancialPayloads | None:
        row = await self._session.scalar(
            select(FinancialPayloadSelection).where(
                FinancialPayloadSelection.research_job_id == research_job_id,
                FinancialPayloadSelection.category == category,
            )
        )
        if row is None:
            return None
        ids = await self._session.scalars(
            select(FinancialPayloadSelectionMember.payload_id)
            .where(FinancialPayloadSelectionMember.selection_id == row.id)
            .order_by(FinancialPayloadSelectionMember.payload_id)
        )
        payload_ids = tuple(ids)
        if len(payload_ids) != row.payload_count:
            raise ValueError("Saved financial payload selection is incomplete")
        return SelectedFinancialPayloads(id=row.id, payload_ids=payload_ids)

    async def _state_for_write(
        self, research_job_id: UUID, user_id: UUID
    ) -> tuple[ResearchJob, FinancialAcquisition]:
        job = await self._owned_job(research_job_id, user_id, lock=True)
        row = await self._session.get(
            FinancialAcquisition, research_job_id, populate_existing=True
        )
        if row is None:
            raise ValueError("Save acquisition policy before selecting evidence")
        return job, row

    async def _recover(self, row: FinancialAcquisition) -> SavedFinancialAcquisitions:
        return SavedFinancialAcquisitions(
            id=row.id,
            research_job_id=row.research_job_id,
            policy=FinancialAcquisitionPolicy.model_validate(row.policy),
            statement_history=await self._payload_selection(
                row.research_job_id, "statement_history"
            ),
            quote=await self._payload_selection(row.research_job_id, "quote"),
            peer_set=None
            if row.peer_set_id is None
            else await self._peer_set(row.peer_set_id),
            peer_set_failure=None
            if row.peer_set_failure is None
            else SavedPeerSetRequestFailure.model_validate(row.peer_set_failure),
            ttm_companies=await self._ttm_companies(row.research_job_id),
        )

    async def _owned_job(
        self, research_job_id: UUID, user_id: UUID, *, lock: bool = False
    ) -> ResearchJob:
        statement = select(ResearchJob).where(
            ResearchJob.id == research_job_id, ResearchJob.user_id == user_id
        )
        if lock:
            statement = statement.with_for_update()
        job = await self._session.scalar(
            statement.execution_options(populate_existing=True)
        )
        if job is None:
            raise ValueError("ResearchJob does not exist for this user")
        return job

    @staticmethod
    def _require_active(job: ResearchJob) -> None:
        if job.status not in Status.ACTIVE:
            raise ValueError("New acquisition selections require an active ResearchJob")
