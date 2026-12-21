"""Atomic publication and owned reads of completed SEC evidence packets."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    EmbeddingPolicy,
    RetrievedChunk,
)
from app.services.research_jobs.sec_evidence.questions import FixedQuery, QuestionSet
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    PublishedEvidencePacket,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    RRF_POLICY_VERSION,
    RetrievalExecutionSettings,
    SearchMethod,
    SecEvidenceRetrievalPolicy,
)
from database.crud.documents.regulatory_filing_chunk_embeddings import (
    RegulatoryFilingChunkEmbeddingRepository,
)
from database.crud.documents.sec_retrieval_configurations import (
    RegisteredSecRetrievalConfiguration,
    SecRetrievalConfigurationRepository,
)
from database.research_jobs.models import ResearchJob
from database.crud.documents.sec_retrieval_scopes import (
    PinnedSecRetrievalScope,
    SecRetrievalScopeRepository,
)
from database.crud.documents.regulatory_filing_chunking_operations import (
    selected_chunk_operation,
)
from database.documents.models import (
    SecEvidencePacket,
    SecEvidencePacketCitation,
    SecEvidencePacketQuery,
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunks,
)


@dataclass(frozen=True)
class AuthoritativeSecEvidence:
    """Fresh detached packet and source scope for one assessment-input operation."""

    packet: PublishedEvidencePacket
    ticker: str
    chunking_policy: ChunkingPolicy
    permitted_document_ids: tuple[int, ...]


type _FixedQuerySlot = tuple[str, FixedQuery, SearchMethod]
"""One packet query position: question ID, fixed query and search method."""


def _fixed_queries(
    question_set: QuestionSet, policy: SecEvidenceRetrievalPolicy
) -> list[_FixedQuerySlot]:
    """List every query position in question, query, then policy method order."""
    return [
        (question.question_id, query, method)
        for question in question_set.questions
        for query in question.queries
        for method in policy.search_methods
    ]


def _check_outcome_order(
    fixed: list[_FixedQuerySlot], query_outcomes: tuple[EvidenceQueryOutcome, ...]
) -> None:
    """Require exactly one outcome per query position, so they zip in order."""
    if [(outcome.query_id, outcome.search_method) for outcome in query_outcomes] != [
        (query.query_id, method) for _, query, method in fixed
    ]:
        raise ValueError("Packet requires every ordered query outcome")


async def _check_citations_selected(
    session: AsyncSession,
    processing_job_id: UUID,
    query_outcomes: tuple[EvidenceQueryOutcome, ...],
) -> None:
    """Require every cited chunk to come from a selected filing's selected operation."""
    citation_keys = {
        (result.document_id, result.operation_id, result.chunk_id)
        for outcome in query_outcomes
        for result in outcome.results
    }
    if not citation_keys:
        return
    membership = SecFilingProcessingJobDocument
    selected_keys = set(
        (
            await session.execute(
                select(
                    membership.filing_document_id,
                    RegulatoryFilingChunkingOperation.id,
                    RegulatoryFilingChunks.chunk_id,
                )
                .join(
                    RegulatoryFilingChunkingOperation,
                    RegulatoryFilingChunkingOperation.filing_document_id
                    == membership.filing_document_id,
                )
                .join(
                    RegulatoryFilingChunks,
                    RegulatoryFilingChunks.chunking_operation_id
                    == RegulatoryFilingChunkingOperation.id,
                )
                .where(
                    membership.processing_job_id == processing_job_id,
                    selected_chunk_operation(),
                    tuple_(
                        membership.filing_document_id,
                        RegulatoryFilingChunkingOperation.id,
                        RegulatoryFilingChunks.chunk_id,
                    ).in_(citation_keys),
                )
            )
        ).tuples()
    )
    if selected_keys != citation_keys:
        raise ValueError("Citation chunk is outside the Selected Filing Set")


@dataclass(frozen=True)
class _PublicationPin:
    """The job's checked configuration pin that a publication writes under."""

    configuration: RegisteredSecRetrievalConfiguration
    settings: RetrievalExecutionSettings

    @property
    def question_set(self) -> QuestionSet:
        return self.settings.question_set

    @property
    def policy(self) -> SecEvidenceRetrievalPolicy:
        return self.settings.packet_policy


class SecEvidencePacketRepository:
    """Publish complete packets once and read them through ResearchJob ownership."""

    def __init__(
        self,
        session: AsyncSession,
        publication_sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        """Bind read access and an independent publication session factory.

        Args:
            session: Session for owned packet and scope reads.
            publication_sessions: Fresh sessions for atomic packet publication.
        """
        self.session = session
        self._publication_sessions = publication_sessions

    async def get_pinned_configuration(
        self, research_job_id: UUID, user_id: UUID
    ) -> RegisteredSecRetrievalConfiguration | None:
        """Recover the owned job's permanent pin; None identifies an unconfigured job."""
        job = await self.session.scalar(
            select(ResearchJob).where(
                ResearchJob.id == research_job_id, ResearchJob.user_id == user_id
            )
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        if job.sec_retrieval_configuration_id is None:
            return None
        record = await SecRetrievalConfigurationRepository(
            self.session
        ).get_for_research_job(
            job.sec_retrieval_configuration_id, research_job_id, user_id
        )
        if record is None:
            raise ValueError("ResearchJob pinned configuration is unavailable")
        return record

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> PublishedEvidencePacket | None:
        """Recover the owned job's configured packet and pinned evidence selection.

        Args:
            research_job_id: ResearchJob whose permanent configuration is used.
            user_id: User who must own that ResearchJob.

        Returns:
            The complete packet exposing selected evidence, or None before publication.

        Raises:
            PermissionError: The user does not own the ResearchJob.
            ValueError: The pin is missing or its saved configuration is invalid.
        """
        configuration = await self.get_pinned_configuration(research_job_id, user_id)
        if configuration is None:
            raise ValueError("ResearchJob has no pinned SEC retrieval configuration")
        return await self.get(research_job_id, user_id, configuration=configuration)

    async def first_unsearchable_filing(
        self,
        research_job_id: UUID,
        user_id: UUID,
        processing_job_id: UUID,
        settings: RetrievalExecutionSettings,
    ) -> str | None:
        """Find a required filing that lacks its pinned chunks or embeddings.

        A filing is required when at least one fixed search could match its
        form and accession.

        Returns:
            The first such filing's accession in selection order, or None when
            every required filing is searchable.
        """
        scope = await SecRetrievalScopeRepository(self.session).get_for_research_job(
            research_job_id, user_id
        )
        membership = SecFilingProcessingJobDocument
        documents = (
            select(
                SecFilingDocument.id,
                SecFilingDocument.form_type,
                SecFilingDocument.accession_number,
            )
            .join(membership, membership.filing_document_id == SecFilingDocument.id)
            .join(
                ResearchJob,
                ResearchJob.sec_filing_processing_job_id
                == membership.processing_job_id,
            )
            .where(
                ResearchJob.id == research_job_id,
                ResearchJob.user_id == user_id,
                membership.processing_job_id == processing_job_id,
            )
            .order_by(membership.id)
        )
        if scope is not None:
            documents = documents.where(
                SecFilingDocument.id.in_(scope.snapshot.document_ids)
            )
        # Item filters can legitimately return no matches. Only form and accession
        # determine whether a filing is required by at least one fixed search.
        filters = {
            (query.filters.form_type, query.filters.accession_number)
            for question in settings.question_set.questions
            for query in question.queries
        }
        required = [
            doc
            for doc in await self.session.execute(documents)
            if any(
                (form is None or form == doc.form_type)
                and (accession is None or accession == doc.accession_number)
                for form, accession in filters
            )
        ]
        if not required:
            return None
        searchable = await RegulatoryFilingChunkEmbeddingRepository(
            self.session
        ).searchable_document_ids(
            processing_job_id=processing_job_id,
            document_ids=tuple(doc.id for doc in required),
            chunking_policy=settings.chunking_policy,
            embedding_policy=settings.embedding_policy,
        )
        return next(
            (doc.accession_number for doc in required if doc.id not in searchable),
            None,
        )

    async def record_unsearchable_filing(
        self, processing_job_id: UUID, accession: str
    ) -> None:
        """Stage the filing an SEC job could not search; the caller commits."""
        await self.session.execute(
            update(SecFilingProcessingJob)
            .where(SecFilingProcessingJob.id == processing_job_id)
            .values(unsearchable_accession=accession)
        )

    async def require_ready_scope(self, research_job_id: UUID, user_id: UUID) -> UUID:
        """Authorize a ResearchJob and verify its completed nonempty SEC scope.

        Args:
            research_job_id: ResearchJob whose authoritative SEC job is checked.
            user_id: User who must own that ResearchJob.

        Returns:
            ID of the completed SEC Filing Processing Job.

        Raises:
            PermissionError: The user does not own the ResearchJob.
            ValueError: The linked job or Selected Filing Set is unready.
        """
        research_job = await self.session.scalar(
            select(ResearchJob).where(
                ResearchJob.id == research_job_id, ResearchJob.user_id == user_id
            )
        )
        if research_job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        processing, _ = await self._ready_processing(research_job)
        return processing.id

    async def _ready_processing(
        self, research_job: ResearchJob
    ) -> tuple[SecFilingProcessingJob, tuple[int, ...]]:
        """Validate fresh readiness and retain the same selected document identities."""
        if research_job.sec_filing_processing_job_id is None:
            raise ValueError("ResearchJob has no authoritative SEC job")
        processing_job = await self.session.get(
            SecFilingProcessingJob,
            research_job.sec_filing_processing_job_id,
            populate_existing=True,
        )
        if (
            processing_job is None
            or processing_job.research_job_id != research_job.id
            or processing_job.ticker != research_job.ticker
        ):
            raise ValueError("Authoritative SEC job does not match ResearchJob scope")
        if processing_job.status is not SecFilingProcessingJobStatus.COMPLETED:
            raise ValueError("Authoritative SEC job must be completed")
        selected_ids = tuple(
            (
                await self.session.scalars(
                    select(SecFilingProcessingJobDocument.filing_document_id).where(
                        SecFilingProcessingJobDocument.processing_job_id
                        == processing_job.id
                    )
                )
            ).all()
        )
        if (
            not selected_ids
            or len(selected_ids) != processing_job.selected_document_count
            or any(value is None for value in selected_ids)
        ):
            raise ValueError("Selected Filing Set is empty or incomplete")
        return processing_job, tuple(
            value for value in selected_ids if value is not None
        )

    async def get_assessment_evidence(
        self,
        research_job_id: UUID,
        user_id: UUID,
        *,
        expected_packet_id: UUID | None = None,
    ) -> AuthoritativeSecEvidence:
        """Recover owned packet, policies and scope without re-entering owned reads.

        All records are freshly read in this call. Shared authorization and
        configuration checks belong only to this operation, never to the session.
        Standalone packet and scope interfaces retain their independent checks.
        """
        job = await self.session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id, ResearchJob.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        processing, selected_ids = await self._ready_processing(job)
        if job.sec_retrieval_configuration_id is None:
            raise ValueError("ResearchJob has no pinned SEC retrieval configuration")
        configuration = await SecRetrievalConfigurationRepository(
            self.session
        ).get_by_id_private(job.sec_retrieval_configuration_id, user_id)
        if configuration is None:
            raise ValueError("ResearchJob pinned configuration is unavailable")
        settings = configuration.configuration.execution_settings
        row = await self._packet_row(
            self.session, research_job_id, user_id, configuration
        )
        if row is None:
            raise ValueError("ResearchJob has no published SEC Evidence Packet")
        scope = await SecRetrievalScopeRepository(self.session)._get_for_job(
            job, configuration, prepared=processing
        )
        packet = self._validate_packet_scope(row, scope)
        if expected_packet_id is not None and packet.id != expected_packet_id:
            raise ValueError("Published packet differs from the expected packet")
        if packet.processing_job_id != processing.id:
            raise ValueError("Packet differs from the authoritative SEC processing job")
        if processing.chunking_policy != settings.chunking_policy.model_dump(
            mode="json"
        ) or processing.embedding_policy != settings.embedding_policy.model_dump(
            mode="json"
        ):
            raise ValueError("Prepared policies differ from pinned retrieval settings")
        return AuthoritativeSecEvidence(
            packet,
            job.ticker,
            settings.chunking_policy,
            scope.snapshot.document_ids if scope is not None else selected_ids,
        )

    async def get(
        self,
        research_job_id: UUID,
        user_id: UUID,
        *,
        configuration: RegisteredSecRetrievalConfiguration,
    ) -> PublishedEvidencePacket | None:
        """Read the packet published under the job's pinned configuration.

        Args:
            research_job_id: ResearchJob that owns the packet.
            user_id: User who must own that ResearchJob.
            configuration: Job-pinned record defining the Question Set,
                methods, fusion, and snapshot.

        Returns:
            The recovered packet, or ``None`` when no owned packet exists.
        """
        pinned = await SecRetrievalConfigurationRepository(
            self.session
        ).get_for_research_job(configuration.id, research_job_id, user_id)
        if pinned is None:
            return None
        if pinned.configuration != configuration.configuration:
            raise ValueError("Packet configuration does not match its pinned record")
        return await self._get(self.session, research_job_id, user_id, configuration)

    @classmethod
    async def _get(
        cls,
        session: AsyncSession,
        research_job_id: UUID,
        user_id: UUID,
        configuration: RegisteredSecRetrievalConfiguration,
    ) -> PublishedEvidencePacket | None:
        """Recover a packet using the caller's transaction."""
        row = await cls._packet_row(session, research_job_id, user_id, configuration)
        if row is None:
            return None
        scope = await SecRetrievalScopeRepository(session).get_for_research_job(
            research_job_id, user_id
        )
        return cls._validate_packet_scope(row, scope)

    @classmethod
    async def _packet_row(
        cls,
        session: AsyncSession,
        research_job_id: UUID,
        user_id: UUID,
        configuration: RegisteredSecRetrievalConfiguration,
    ) -> SecEvidencePacket | None:
        """Load the packet pinned to the configuration, with its children."""
        settings = configuration.configuration.execution_settings
        set_id = settings.question_set.set_id
        version = settings.question_set.version
        row = await session.scalar(
            select(SecEvidencePacket)
            .join(ResearchJob, ResearchJob.id == SecEvidencePacket.research_job_id)
            .join(
                SecFilingProcessingJob,
                SecFilingProcessingJob.id == SecEvidencePacket.processing_job_id,
            )
            .where(
                SecEvidencePacket.research_job_id == research_job_id,
                ResearchJob.user_id == user_id,
                SecEvidencePacket.question_set_id == set_id,
                SecEvidencePacket.question_set_version == version,
                SecEvidencePacket.retrieval_policy_id == settings.packet_policy.value,
                SecEvidencePacket.retrieval_policy_version == RRF_POLICY_VERSION,
                SecEvidencePacket.rrf_k == settings.retrieval_policy.rrf_k,
                SecEvidencePacket.configuration_record_id == configuration.id,
                SecEvidencePacket.configuration_execution_digest
                == configuration.configuration.execution_digest,
                SecEvidencePacket.processing_job_id
                == ResearchJob.sec_filing_processing_job_id,
                SecEvidencePacket.content_digest
                == settings.question_set.content_digest,
                ResearchJob.sec_retrieval_configuration_id == configuration.id,
                SecFilingProcessingJob.chunking_policy
                == settings.chunking_policy.model_dump(mode="json"),
                SecFilingProcessingJob.embedding_policy
                == settings.embedding_policy.model_dump(mode="json"),
            )
            .options(
                selectinload(SecEvidencePacket.configuration),
                selectinload(SecEvidencePacket.queries).selectinload(
                    SecEvidencePacketQuery.citations
                ),
            )
        )
        if row is None:
            if settings.latest_filings is not None:
                mismatched = await session.scalar(
                    select(SecEvidencePacket.id).where(
                        SecEvidencePacket.research_job_id == research_job_id,
                        SecEvidencePacket.question_set_id == set_id,
                        SecEvidencePacket.question_set_version == version,
                    )
                )
                if mismatched is not None:
                    raise ValueError(
                        "Stored packet differs from pinned configuration or prepared policies"
                    )
            return None
        return row

    @classmethod
    def _validate_packet_scope(
        cls, row: SecEvidencePacket, scope: PinnedSecRetrievalScope | None
    ) -> PublishedEvidencePacket:
        """Apply the same retained-packet checks to standalone and composed reads."""
        if row.retrieval_scope_id != (scope.id if scope else None):
            raise ValueError(
                "Stored packet retrieval scope differs from ResearchJob pin"
            )
        packet = cls._recover(row)
        if scope is not None and any(
            result.document_id not in scope.snapshot.document_ids
            for outcome in packet.query_outcomes
            for result in outcome.results
        ):
            raise ValueError("Stored citation is outside the pinned retrieval scope")
        return packet

    async def publish(
        self,
        research_job_id: UUID,
        user_id: UUID,
        query_outcomes: tuple[EvidenceQueryOutcome, ...],
        *,
        configuration: RegisteredSecRetrievalConfiguration,
        expected_processing_job_id: UUID | None = None,
    ) -> PublishedEvidencePacket:
        """Publish all successful ordered query results in one transaction.

        The ResearchJob and its SEC scope must already be committed so the
        independent publication session can read them.

        Args:
            research_job_id: ResearchJob that owns the packet.
            user_id: User who must own that ResearchJob.
            query_outcomes: One successful result tuple per fixed query and
                required method, in query order then policy method order.
            configuration: Job-pinned record defining methods, fusion, and snapshot.
            expected_processing_job_id: Optional assertion of the pinned SEC job.

        Returns:
            The existing matching packet or the newly published packet.

        Raises:
            PermissionError: The user does not own the ResearchJob.
            ValueError: Scope, digest, query order, or citations are invalid.
        """

        async with self._publication_sessions() as session:
            async with session.begin():
                return await self._publish_in_transaction(
                    session,
                    research_job_id,
                    user_id,
                    query_outcomes,
                    configuration=configuration,
                    expected_processing_job_id=expected_processing_job_id,
                )

    async def _publish_in_transaction(
        self,
        session: AsyncSession,
        research_job_id: UUID,
        user_id: UUID,
        query_outcomes: tuple[EvidenceQueryOutcome, ...],
        *,
        configuration: RegisteredSecRetrievalConfiguration,
        expected_processing_job_id: UUID | None,
    ) -> PublishedEvidencePacket:
        """Lock, validate, and write using only the publication transaction.

        Every step runs after the ResearchJob row lock, so concurrent publishers
        serialize and the later one reuses the packet found by the re-check.
        The pin, scope and citation checks read rows under that lock.
        """
        job, processing_job = await self._lock_completed_scope(
            session, research_job_id, user_id, expected_processing_job_id
        )
        pin = await self._check_pin(session, job, processing_job, configuration)
        scope = await self._check_scope_membership(
            session, research_job_id, user_id, query_outcomes
        )
        if (existing := await self._existing_for(session, job, pin)) is not None:
            return existing
        fixed = _fixed_queries(pin.question_set, pin.policy)
        _check_outcome_order(fixed, query_outcomes)
        await _check_citations_selected(session, processing_job.id, query_outcomes)
        return await self._write_packet(
            session, job, processing_job, scope, pin, fixed, query_outcomes
        )

    @staticmethod
    async def _lock_completed_scope(
        session: AsyncSession,
        research_job_id: UUID,
        user_id: UUID,
        expected_processing_job_id: UUID | None,
    ) -> tuple[ResearchJob, SecFilingProcessingJob]:
        """Lock the owned ResearchJob and return its completed authoritative SEC job."""
        job = await session.scalar(
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id, ResearchJob.user_id == user_id)
            .with_for_update()
        )
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        if job.sec_filing_processing_job_id is None:
            raise ValueError("ResearchJob has no authoritative SEC job")
        if (
            expected_processing_job_id is not None
            and job.sec_filing_processing_job_id != expected_processing_job_id
        ):
            raise ValueError("ResearchJob SEC scope changed during packet execution")
        processing_job = await session.get(
            SecFilingProcessingJob, job.sec_filing_processing_job_id
        )
        if (
            processing_job is None
            or processing_job.research_job_id != research_job_id
            or processing_job.status is not SecFilingProcessingJobStatus.COMPLETED
        ):
            raise ValueError("Authoritative SEC job must be completed")
        return job, processing_job

    @staticmethod
    async def _check_pin(
        session: AsyncSession,
        job: ResearchJob,
        processing_job: SecFilingProcessingJob,
        configuration: RegisteredSecRetrievalConfiguration,
    ) -> _PublicationPin:
        """Require the caller's configuration and prepared policies to match the pin."""
        if job.sec_retrieval_configuration_id != configuration.id:
            raise ValueError("Packet configuration differs from ResearchJob pin")
        pinned = await SecRetrievalConfigurationRepository(
            session
        ).get_for_research_job(configuration.id, job.id, job.user_id)
        if pinned is None or pinned.configuration != configuration.configuration:
            raise ValueError("Packet configuration does not match its pinned record")
        settings = pinned.configuration.execution_settings
        if (
            ChunkingPolicy.model_validate(processing_job.chunking_policy),
            EmbeddingPolicy.model_validate(processing_job.embedding_policy),
        ) != (settings.chunking_policy, settings.embedding_policy):
            raise ValueError("Prepared policies differ from pinned configuration")
        return _PublicationPin(configuration, settings)

    @staticmethod
    async def _check_scope_membership(
        session: AsyncSession,
        research_job_id: UUID,
        user_id: UUID,
        query_outcomes: tuple[EvidenceQueryOutcome, ...],
    ) -> PinnedSecRetrievalScope | None:
        """Return the job's retrieval scope after checking every citation is inside it."""
        scope = await SecRetrievalScopeRepository(session).get_for_research_job(
            research_job_id, user_id
        )
        if scope is not None and any(
            result.document_id not in scope.snapshot.document_ids
            for outcome in query_outcomes
            for result in outcome.results
        ):
            raise ValueError("Citation document is outside the pinned retrieval scope")
        return scope

    @classmethod
    async def _existing_for(
        cls, session: AsyncSession, job: ResearchJob, pin: _PublicationPin
    ) -> PublishedEvidencePacket | None:
        """Re-check for a packet published under the pin before this lock was taken."""
        return await cls._get(session, job.id, job.user_id, pin.configuration)

    @staticmethod
    async def _write_packet(
        session: AsyncSession,
        job: ResearchJob,
        processing_job: SecFilingProcessingJob,
        scope: PinnedSecRetrievalScope | None,
        pin: _PublicationPin,
        fixed: list[_FixedQuerySlot],
        query_outcomes: tuple[EvidenceQueryOutcome, ...],
    ) -> PublishedEvidencePacket:
        """Add the packet, its ordered queries and their ranked citations."""
        packet = PublishedEvidencePacket(
            id=uuid4(),
            retrieval_scope_id=scope.id if scope else None,
            research_job_id=job.id,
            processing_job_id=processing_job.id,
            question_set=pin.question_set,
            query_outcomes=query_outcomes,
            retrieval_policy_id=pin.policy.value,
            retrieval_policy_version=RRF_POLICY_VERSION,
            rrf_k=pin.settings.retrieval_policy.rrf_k,
            configuration_record_id=pin.configuration.id,
            configuration_execution_digest=pin.configuration.configuration.execution_digest,
            evidence_selection=pin.settings.evidence_selection,
        )
        row = SecEvidencePacket(
            id=packet.id,
            research_job_id=packet.research_job_id,
            processing_job_id=packet.processing_job_id,
            retrieval_scope_id=packet.retrieval_scope_id,
            question_set_id=packet.question_set.set_id,
            question_set_version=packet.question_set.version,
            retrieval_policy_id=packet.retrieval_policy_id,
            retrieval_policy_version=packet.retrieval_policy_version,
            rrf_k=packet.rrf_k,
            configuration_record_id=packet.configuration_record_id,
            configuration_execution_digest=packet.configuration_execution_digest,
            content_digest=packet.question_set.content_digest,
            question_set_snapshot=packet.question_set.model_dump(mode="json"),
        )
        session.add(row)
        for position, ((question_id, query, method), outcome) in enumerate(
            zip(fixed, query_outcomes)
        ):
            query_row = SecEvidencePacketQuery(
                position=position,
                question_id=question_id,
                query_id=query.query_id,
                search_method=method.value,
                query_snapshot=query.model_dump(mode="json"),
                outcome="succeeded",
            )
            row.queries.append(query_row)
            for rank, result in enumerate(outcome.results):
                query_row.citations.append(
                    SecEvidencePacketCitation(
                        packet_id=row.id,
                        processing_job_id=processing_job.id,
                        filing_document_id=result.document_id,
                        chunking_operation_id=result.operation_id,
                        chunk_id=result.chunk_id,
                        rank=rank,
                        citation_snapshot=result.model_dump(mode="json"),
                    )
                )
        await session.flush()
        return packet

    @staticmethod
    def _recover(row: SecEvidencePacket) -> PublishedEvidencePacket:
        """Validate and reconstruct a complete packet from its durable rows.

        Args:
            row: Packet row with ordered query and citation relationships.

        Returns:
            The immutable extractive packet contract.

        Raises:
            ValueError: Snapshot, query, or citation provenance is inconsistent.
        """
        question_set = QuestionSet.model_validate(row.question_set_snapshot)
        if question_set.content_digest != row.content_digest:
            raise ValueError("Stored Question Set snapshot has a different digest")
        if row.configuration is None:
            raise ValueError("Stored packet configuration is missing")
        configuration = SecRetrievalConfigurationRepository._recover(row.configuration)
        settings = configuration.configuration.execution_settings
        if (
            row.configuration_execution_digest
            != configuration.configuration.execution_digest
            or question_set != settings.question_set
            or row.retrieval_policy_id != settings.packet_policy.value
            or row.retrieval_policy_version != settings.retrieval_policy.version
            or row.rrf_k != settings.retrieval_policy.rrf_k
        ):
            raise ValueError("Stored packet differs from pinned configuration")
        fixed_queries = _fixed_queries(question_set, settings.packet_policy)
        if len(fixed_queries) != len(row.queries):
            raise ValueError("Stored packet is missing query outcomes")
        outcomes = []
        for position, (query_row, (question_id, query, method)) in enumerate(
            zip(row.queries, fixed_queries)
        ):
            if (
                query_row.position != position
                or query_row.question_id != question_id
                or query_row.query_id != query.query_id
                or query_row.search_method != method.value
                or query_row.query_snapshot != query.model_dump(mode="json")
                or query_row.outcome != "succeeded"
            ):
                raise ValueError("Stored packet query does not match its snapshot")
            results = []
            for rank, citation in enumerate(query_row.citations):
                result = RetrievedChunk.model_validate(citation.citation_snapshot)
                if (
                    citation.rank != rank
                    or citation.chunk_id != result.chunk_id
                    or citation.filing_document_id != result.document_id
                    or citation.chunking_operation_id != result.operation_id
                ):
                    raise ValueError("Stored citation does not match its source link")
                results.append(result)
            outcomes.append(
                EvidenceQueryOutcome(
                    query_id=query.query_id,
                    results=tuple(results),
                    search_method=method,
                )
            )
        return PublishedEvidencePacket(
            id=row.id,
            retrieval_scope_id=row.retrieval_scope_id,
            research_job_id=row.research_job_id,
            processing_job_id=row.processing_job_id,
            question_set=question_set,
            query_outcomes=tuple(outcomes),
            retrieval_policy_id=row.retrieval_policy_id,
            retrieval_policy_version=row.retrieval_policy_version,
            rrf_k=row.rrf_k,
            configuration_record_id=row.configuration_record_id,
            configuration_execution_digest=row.configuration_execution_digest,
            evidence_selection=settings.evidence_selection,
        )
