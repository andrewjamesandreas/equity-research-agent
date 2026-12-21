"""Register immutable SEC retrieval snapshots and recover authorized records."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.documents.models import SecRetrievalConfiguration as ConfigurationRow


@dataclass(frozen=True)
class RegisteredSecRetrievalConfiguration:
    """Durable record identity, ownership, origin, and validated execution snapshot."""

    id: UUID
    configuration: SecRetrievalConfiguration
    scope: Literal["application_default", "user_private"]
    owner_user_id: UUID | None
    created_at: datetime


class SecRetrievalConfigurationRepository:
    """Register and read snapshots; the caller owns commit and rollback."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def register(
        self,
        configuration: SecRetrievalConfiguration,
        *,
        owner_user_id: UUID | None,
    ) -> RegisteredSecRetrievalConfiguration:
        """Register a private snapshot, or an application default with owner None.

        Revalidate even model-copy inputs. Exact records reuse their ID while
        different origins retain separate IDs. Conflicting execution content
        under the same scoped identity/version raises ValueError. Registration
        participates in the caller's transaction, including its concurrency lock.
        Application-default writes are intended for trusted application wiring.
        """
        configuration = SecRetrievalConfiguration.model_validate(
            configuration.model_dump(mode="json")
        )
        scope = "application_default" if owner_user_id is None else "user_private"
        # Serialize absent-row checks as well as writes until the caller commits.
        # PostgreSQL's hash is only a lock key, never an execution identity.
        await self.session.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended(jsonb_build_array("
                "'sec_retrieval_configurations', CAST(:scope AS text), "
                "CAST(:owner AS text), CAST(:identity AS text), "
                "CAST(:version AS text))::text, 0))"
            ),
            {
                "scope": scope,
                "owner": str(owner_user_id) if owner_user_id is not None else None,
                "identity": configuration.configuration_id,
                "version": configuration.version,
            },
        )
        identity = (
            ConfigurationRow.scope == scope,
            ConfigurationRow.owner_user_id == owner_user_id,
            ConfigurationRow.configuration_id == configuration.configuration_id,
            ConfigurationRow.version == configuration.version,
        )
        rows = (
            await self.session.scalars(select(ConfigurationRow).where(*identity))
        ).all()
        for row in rows:
            existing = self._recover(row)
            if (
                existing.configuration.execution_settings
                != configuration.execution_settings
            ):
                raise ValueError(
                    "Configuration identity/version has conflicting execution settings"
                )
            if existing.configuration.provenance == configuration.provenance:
                return existing
        row = ConfigurationRow(
            configuration_id=configuration.configuration_id,
            version=configuration.version,
            execution_settings=configuration.execution_settings.model_dump(mode="json"),
            execution_digest=configuration.execution_digest,
            scope=scope,
            owner_user_id=owner_user_id,
            provenance=configuration.provenance.model_dump(mode="json"),
        )
        self.session.add(row)
        await self.session.flush()
        return self._recover(row)

    async def get_private_ids(
        self, record_ids: Sequence[UUID | None], user_id: UUID
    ) -> set[UUID]:
        """Identify the user's private records without loading full snapshots."""
        return set(
            await self.session.scalars(
                select(ConfigurationRow.id).where(
                    ConfigurationRow.id.in_(record_ids),
                    ConfigurationRow.owner_user_id == user_id,
                    ConfigurationRow.scope == "user_private",
                )
            )
        )

    async def get_by_id_private(
        self, record_id: UUID, user_id: UUID
    ) -> RegisteredSecRetrievalConfiguration | None:
        """Read shared defaults or the user's private record, hiding other owners."""
        row = await self.session.scalar(
            select(ConfigurationRow).where(
                ConfigurationRow.id == record_id,
                or_(
                    ConfigurationRow.scope == "application_default",
                    ConfigurationRow.owner_user_id == user_id,
                ),
            )
        )
        return self._recover(row) if row is not None else None

    async def get_for_research_job(
        self, record_id: UUID, research_job_id: UUID, user_id: UUID
    ) -> RegisteredSecRetrievalConfiguration | None:
        """Read only the pinned snapshot of an owned job in an accessible scope."""
        job = await ResearchJobRepository(self.session).get_by_id_private(
            research_job_id, user_id
        )
        if job is None or job.sec_retrieval_configuration_id != record_id:
            return None
        return await self.get_by_id_private(record_id, job.user_id)

    @staticmethod
    def _recover(row: ConfigurationRow) -> RegisteredSecRetrievalConfiguration:
        configuration = SecRetrievalConfiguration.model_validate(
            {
                "configuration_id": row.configuration_id,
                "version": row.version,
                "execution_settings": row.execution_settings,
                "execution_digest": row.execution_digest,
                "provenance": row.provenance,
            }
        )
        if (
            configuration.execution_settings.model_dump(mode="json")
            != row.execution_settings
            or configuration.provenance.model_dump(mode="json") != row.provenance
            or configuration.execution_digest != row.execution_digest
        ):
            raise ValueError("Stored configuration snapshot is incomplete")
        if row.scope not in ("application_default", "user_private"):
            raise ValueError("Stored configuration has invalid ownership scope")
        return RegisteredSecRetrievalConfiguration(
            id=row.id,
            configuration=configuration,
            scope=row.scope,
            owner_user_id=row.owner_user_id,
            created_at=row.created_at,
        )
