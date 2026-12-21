"""Caller-committed financial publication with owned, verified detached reads."""

import json
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_analysis_sets import (
    FinancialAnalysisContent,
    FinancialAnalysisSet,
    FinancialAnalysisSources,
    FinancialEvidenceReference,
    content_digest,
    evidence_locators,
)
from app.domain.financial_payloads import DurableProviderPayload
from database.financial.provider_payloads import BronzeProviderPayload
from database.research_jobs.models import ResearchJob, Status
from database.crud.financial.acquisitions import FinancialAcquisitionRepository
from database.crud.financial.standardized_ttm_snapshots import (
    SilverTtmSnapshotRepository,
)
from database.financial.analysis_sets import GoldFinancialAnalysisSet


class FinancialAnalysisSetRepository:
    """Serialize publication on the owned job; retain original saved semantics."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_owned_job(self, job_id: UUID, user_id: UUID) -> ResearchJob:
        """Lock and refresh the owned lifecycle before selecting a publication."""
        job = await self.session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == job_id, ResearchJob.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        return job

    async def get_sources(
        self, job_id: UUID, user_id: UUID
    ) -> FinancialAnalysisSources:
        """Detach exactly selected sources, rejecting pending and corrupt coverage."""
        saved = await FinancialAcquisitionRepository(self.session).get_for_research_job(
            job_id, user_id
        )
        if saved is None or saved.statement_history is None or saved.quote is None:
            raise ValueError(
                "Financial Analysis Set requires selected statements and quote"
            )
        if (saved.peer_set is None) == (saved.peer_set_failure is None):
            raise ValueError(
                "Financial Analysis Set requires one final Peer Set outcome"
            )
        if any(company.outcome is None for company in saved.ttm_companies):
            raise ValueError("Financial Analysis Set has pending TTM outcomes")
        if saved.peer_set is not None and saved.peer_set.research_job_id != job_id:
            raise ValueError("Selected Peer Set belongs to another ResearchJob")
        for company in saved.ttm_companies:
            if company.outcome is not None and (
                company.outcome.research_job_id != job_id
                or company.outcome.symbol != company.symbol
            ):
                raise ValueError("Selected TTM outcome ownership or company differs")
        ids = (*saved.statement_history.payload_ids, *saved.quote.payload_ids)
        rows = tuple(
            await self.session.scalars(
                select(BronzeProviderPayload)
                .where(BronzeProviderPayload.id.in_(ids))
                .order_by(BronzeProviderPayload.id)
                .execution_options(populate_existing=True)
            )
        )
        if len(rows) != len(ids) or any(row.research_job_id != job_id for row in rows):
            raise ValueError(
                "Selected financial payload ownership or membership differs"
            )
        return FinancialAnalysisSources(
            selections=saved,
            payloads=tuple(DurableProviderPayload.model_validate(row) for row in rows),
        )

    async def publish(
        self, job_id: UUID, user_id: UUID, content: FinancialAnalysisContent
    ) -> FinancialAnalysisSet:
        """Publish authoritative service-built content atomically; never commit.

        The application validates provider interpretation before calling this
        storage boundary. Replays compare the entire saved content, including
        formula inputs and outcomes, rather than replacing a selected snapshot.
        """
        job = await self.lock_owned_job(job_id, user_id)
        sources = await self.get_sources(job_id, user_id)
        if (
            sources != content.sources
            or content.preparation.selections != sources.selections
        ):
            raise ValueError("Financial publication differs from selected sources")
        existing = await self.get_for_research_job(job_id, user_id)
        if existing is not None:
            if existing.content != content:
                raise ValueError(
                    "Financial publication conflicts with selected analysis"
                )
            return existing
        if job.status not in Status.ACTIVE:
            raise ValueError("Terminal ResearchJobs cannot publish financial analysis")
        identity = uuid4()
        row = GoldFinancialAnalysisSet(
            id=identity,
            research_job_id=job_id,
            snapshot=content.model_dump(mode="json"),
            snapshot_digest=content_digest(content.model_dump(mode="json")),
            references=[
                item.model_dump(mode="json")
                for item in evidence_locators(identity, content)
            ],
        )
        self.session.add(row)
        await self.session.flush()
        return await self._read(row, sources)

    async def get_for_research_job(
        self, job_id: UUID, user_id: UUID
    ) -> FinancialAnalysisSet | None:
        """Verify saved versions, digest, references and sources; do not reinterpret."""
        job = await self.session.scalar(
            select(ResearchJob).where(
                ResearchJob.id == job_id, ResearchJob.user_id == user_id
            )
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        row = await self.session.scalar(
            select(GoldFinancialAnalysisSet)
            .where(GoldFinancialAnalysisSet.research_job_id == job_id)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        return await self._read(row, await self.get_sources(job_id, user_id))

    async def _read(
        self, row: GoldFinancialAnalysisSet, sources: FinancialAnalysisSources
    ) -> FinancialAnalysisSet:
        content = FinancialAnalysisContent.model_validate_json(json.dumps(row.snapshot))
        if content_digest(content.model_dump(mode="json")) != row.snapshot_digest:
            raise ValueError("Financial Analysis Set snapshot digest differs")
        if (
            content.sources != sources
            or content.preparation.selections != sources.selections
        ):
            raise ValueError("Financial Analysis Set retained sources differ")
        references = evidence_locators(row.id, content)
        if row.references != [item.model_dump(mode="json") for item in references]:
            raise ValueError("Financial Analysis Set evidence manifest differs")
        if sources.selections.research_job_id != row.research_job_id:
            raise ValueError("Financial Analysis Set source ownership differs")
        saved_ttm = await SilverTtmSnapshotRepository(
            self.session
        ).list_for_research_job(row.research_job_id)
        by_id = {item.id: item for item in saved_ttm}
        if any(by_id.get(item.id) != item for item in content.ttm_snapshots):
            raise ValueError("Financial Analysis Set Silver TTM sources differ")
        return FinancialAnalysisSet(
            id=row.id,
            research_job_id=row.research_job_id,
            published_at=row.published_at,
            content=content,
            references=references,
        )

    async def get_evidence(
        self, job_id: UUID, user_id: UUID, set_id: UUID, reference_id: UUID
    ) -> FinancialEvidenceReference:
        """Resolve only a reference owned by this job's exact selected publication."""
        ready = await self.get_for_research_job(job_id, user_id)
        if ready is None or ready.id != set_id:
            raise ValueError(
                "Financial Analysis Set does not belong to this ResearchJob"
            )
        return ready.resolve_evidence(reference_id)
