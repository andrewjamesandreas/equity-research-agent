"""Owned assessment inputs recovered from published packets and stored sources."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
    SelectedEvidenceSource,
    assemble_question_input,
)
from app.services.documents.regulatory_filings.policies import (
    ChunkMetadata,
    ChunkingPolicy,
)
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
)

if TYPE_CHECKING:
    from app.services.research_jobs.sec_evidence.retrieval import (
        PublishedEvidencePacket,
    )


@dataclass(frozen=True)
class AuthoritativeQuestionInputs:
    """Fresh owned evidence for one read operation; never retained on a session."""

    context: ResearchJobContext
    packet: PublishedEvidencePacket
    inputs: tuple[QuestionAssessmentInput, ...]


class QuestionAssessmentInputRepository:
    """Read-only reconstruction; the caller owns the session and transaction."""

    def __init__(
        self,
        session: AsyncSession,
        publication_sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self.session = session
        self._packets = SecEvidencePacketRepository(session, publication_sessions)

    async def get_for_research_job(
        self,
        research_job_id: UUID,
        user_id: UUID,
        question_id: str,
        *,
        expected_packet_id: UUID | None = None,
    ) -> QuestionAssessmentInput:
        """Recover one input from the owned job's published packet and pins.

        Args:
            research_job_id: ResearchJob whose authoritative packet is recovered.
            user_id: User who must own the ResearchJob.
            question_id: Question in that packet's pinned Question Set.
            expected_packet_id: Optional assertion of the preparation handoff.

        Raises:
            PermissionError: The ResearchJob is not owned by this user.
            ValueError: Publication, scope, policies or stored evidence disagree.
        """
        recovered = await self.get_batch_for_research_job(
            research_job_id,
            user_id,
            question_ids=(question_id,),
            expected_packet_id=expected_packet_id,
        )
        return recovered.inputs[0]

    async def get_batch_for_research_job(
        self,
        research_job_id: UUID,
        user_id: UUID,
        *,
        question_ids: tuple[str, ...] | None = None,
        expected_packet_id: UUID | None = None,
    ) -> AuthoritativeQuestionInputs:
        """Validate shared pins once and batch-read distinct selected sources.

        Omitting question IDs reconstructs the complete pinned Question Set in
        saved order. Every call reads current authoritative records, including
        repeated calls in the same transaction; returned values carry no reusable
        permission or claim authority. The caller owns the transaction.

        Raises:
            PermissionError: The ResearchJob is not owned by this user.
            ValueError: Requested questions, retained evidence or pins disagree.
        """
        evidence = await self._packets.get_assessment_evidence(
            research_job_id, user_id, expected_packet_id=expected_packet_id
        )
        packet = evidence.packet
        selected = packet.selected_evidence
        requested = (
            tuple(question.question_id for question in packet.question_set.questions)
            if question_ids is None
            else question_ids
        )
        if len(set(requested)) != len(requested) or any(
            question_id not in selected for question_id in requested
        ):
            raise ValueError("Question is not in the packet's pinned Question Set")
        sources = await self._selected_sources(
            tuple(
                dict.fromkeys(
                    (item.chunk.chunk_id, item.chunk.operation_id)
                    for question_id in requested
                    for item in selected[question_id]
                )
            )
        )
        context = ResearchJobContext(
            research_job_id=research_job_id,
            owner_user_id=user_id,
            ticker=evidence.ticker,
            packet_id=packet.id,
        )
        return AuthoritativeQuestionInputs(
            context=context,
            packet=packet,
            inputs=tuple(
                assemble_question_input(
                    context=context,
                    packet=packet,
                    question_id=question_id,
                    sources=sources,
                    permitted_document_ids=evidence.permitted_document_ids,
                    chunking_policy=evidence.chunking_policy,
                )
                for question_id in requested
            ),
        )

    async def _selected_sources(
        self, identities: tuple[tuple[str, UUID], ...]
    ) -> tuple[SelectedEvidenceSource, ...]:
        """Read only the selected chunk/operation pairs with one joined query."""
        if not identities:
            return ()
        rows = (
            await self.session.execute(
                select(
                    RegulatoryFilingChunks,
                    RegulatoryFilingChunkingOperation,
                    SecFilingDocument,
                )
                .join(
                    RegulatoryFilingChunkingOperation,
                    RegulatoryFilingChunks.chunking_operation_id
                    == RegulatoryFilingChunkingOperation.id,
                )
                .join(
                    SecFilingDocument,
                    RegulatoryFilingChunkingOperation.filing_document_id
                    == SecFilingDocument.id,
                )
                .where(
                    tuple_(
                        RegulatoryFilingChunks.chunk_id,
                        RegulatoryFilingChunks.chunking_operation_id,
                    ).in_(identities)
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        return tuple(
            self._source(chunk, operation, document)
            for chunk, operation, document in rows
        )

    @staticmethod
    def _source(
        chunk: RegulatoryFilingChunks,
        operation: RegulatoryFilingChunkingOperation,
        document: SecFilingDocument,
    ) -> SelectedEvidenceSource:
        """Validate redundant stored provenance before detaching immutable values."""
        if operation.status is not RegulatoryFilingChunkingOperationStatus.COMPLETED:
            raise ValueError("Selected chunking operation is not completed")
        metadata = ChunkMetadata.model_validate(chunk.chunk_metadata)
        if (metadata.document_id, metadata.document_sha256) != (
            document.id,
            document.content_sha256,
        ):
            raise ValueError(
                "Stored chunk provenance differs from its SEC Filing Document"
            )
        if any(
            getattr(chunk, field) != getattr(metadata, field)
            for field in (
                "filing_section",
                "section_path",
                "start_offset",
                "end_offset",
            )
        ):
            raise ValueError("Stored chunk location differs from its metadata")
        pages = metadata.document_page or []
        if (chunk.document_page_start, chunk.document_page_end) != (
            pages[0] if pages else None,
            pages[-1] if pages else None,
        ):
            raise ValueError("Stored chunk pages differ from its metadata")
        policy = ChunkingPolicy(
            policy_id=operation.chunker_policy_id,
            version=operation.chunker_policy_version,
            strategy=operation.chunker_strategy,
            tokenizer=operation.chunker_tokenizer,
            max_tokens=operation.chunker_max_tokens,
            overlap_tokens=operation.chunker_overlap_tokens,
        )
        if (chunk.chunker_policy_id, chunk.chunker_policy_version) != (
            policy.policy_id,
            policy.version,
        ):
            raise ValueError("Stored chunk policy differs from its chunking operation")
        if not isinstance(document.submission_metadata, dict):
            raise ValueError("Invalid SEC submission metadata")
        report_date = document.submission_metadata.get(
            "report_date", document.submission_metadata.get("reportDate")
        )
        if (
            report_date is not None
            and report_date != ""
            and not isinstance(report_date, str)
        ):
            raise ValueError("Invalid SEC reporting-period metadata")
        return SelectedEvidenceSource(
            chunk_id=chunk.chunk_id,
            operation_id=operation.id,
            content=chunk.chunk_content,
            chunk_content_sha256=metadata.chunk_content_sha256,
            document_id=document.id,
            document_sha256=document.content_sha256,
            source_url=document.source_url,
            cik=document.cik,
            accession_number=document.accession_number,
            document_name=document.document_name,
            form_type=document.form_type,
            filing_date=document.filing_date,
            reporting_period=date.fromisoformat(report_date) if report_date else None,
            filing_section=metadata.filing_section,
            section_path=metadata.section_path,
            section_heading=metadata.section_heading,
            source_anchor=metadata.source_anchor,
            part=metadata.part,
            item=metadata.item,
            document_pages=tuple(pages),
            start_offset=chunk.start_offset,
            end_offset=chunk.end_offset,
            chunk_index=chunk.chunk_index,
            chunking_policy=policy,
        )
