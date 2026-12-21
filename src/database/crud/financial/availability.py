"""Read and pin the final owned financial availability."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAvailabilityFailure,
    FinancialUnavailable,
    FinancialUnavailableReason,
)
from app.domain.financial_analysis_sets import FinancialAnalysisSet
from database.financial.unavailability import FinancialUnavailability
from database.crud.financial.analysis_sets import FinancialAnalysisSetRepository


class FinancialAvailabilityRepository:
    """Serialize unavailable outcomes against the existing publication path."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._analysis = FinancialAnalysisSetRepository(session)

    async def get_for_research_job(
        self, job_id: UUID, user_id: UUID
    ) -> FinancialAnalysisSet | FinancialUnavailable | None:
        """Return the final publication or unavailable reason after owned verification."""
        analysis = await self._analysis.get_for_research_job(job_id, user_id)
        row = await self._session.get(FinancialUnavailability, job_id)
        if row is None:
            return analysis
        if analysis is not None:
            raise ValueError("ResearchJob has conflicting financial outcomes")
        return FinancialUnavailable(
            research_job_id=job_id,
            failure=FinancialAvailabilityFailure(
                reason=FinancialUnavailableReason(row.reason),
                category=FinancialAcquisitionCategory(row.category),
                http_status=row.http_status,
            ),
        )

    async def record_unavailable(
        self, job_id: UUID, user_id: UUID, failure: FinancialAvailabilityFailure
    ) -> FinancialAnalysisSet | FinancialUnavailable:
        """Keep the first final outcome and flush new unavailability in the caller's transaction."""
        await self._analysis.lock_owned_job(job_id, user_id)
        saved = await self.get_for_research_job(job_id, user_id)
        if saved is not None:
            return saved
        self._session.add(
            FinancialUnavailability(
                research_job_id=job_id,
                reason=failure.reason,
                category=failure.category,
                http_status=failure.http_status,
            )
        )
        await self._session.flush()
        return FinancialUnavailable(research_job_id=job_id, failure=failure)
