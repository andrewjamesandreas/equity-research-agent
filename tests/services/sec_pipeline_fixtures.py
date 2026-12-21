"""Small durable SEC publications for lifecycle tests, with all guards enabled.

The broad pipeline fixture still produces evidence through real chunking/search.
These builders start downstream tests at owned committed boundaries instead:
they retain real policy snapshots, source metadata, checksums, SQL constraints,
claim transitions and publication validation. No mutable state is shared across
tests and every session uses the test's isolated engine.
"""

from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select


from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    filing_selection_policy,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import SearchMethod
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    RetrievedChunk,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from app.services.research_jobs.sec_evidence.retrieval import (
    EvidenceQueryOutcome,
    PublishedEvidencePacket,
)
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository
from database.research_jobs.models import ResearchJob
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunkEmbedding,
    RegulatoryFilingChunkEmbeddingStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
)


BROAD_QUESTION_IDS = (
    "q01-products-services-10k",
    "q01-annual-product-revenue-mix-10k",
    "q01-quarterly-product-revenue-mix-10q",
    "q07-annual-gross-margin-10k",
    "q08-annual-cash-conversion-10k",
    "q11-annual-liquidity-assessment-10k",
    "q12-annual-debt-maturities-10k",
    "q18-annual-supply-risk-10k",
    "q19-annual-margin-outlook-10k",
    "q20-quarterly-legal-development-10q",
)
QUESTION_SCENARIOS = {
    "broad": BROAD_QUESTION_IDS,
    "cited": BROAD_QUESTION_IDS[:1],
    "empty": BROAD_QUESTION_IDS[2:3],
    "mixed": (BROAD_QUESTION_IDS[0], BROAD_QUESTION_IDS[2]),
    "budget": BROAD_QUESTION_IDS[:2],
    "recovery": BROAD_QUESTION_IDS[:3],
}


def pipeline_configuration(
    configuration: SecRetrievalConfiguration, *, questions: str = "cited"
) -> SecRetrievalConfiguration:
    """Keep complete champion policies while selecting the required question roles."""
    available = {
        question.question_id: question
        for question in configuration.execution_settings.question_set.questions
    }
    question_set = QuestionSet(
        set_id="pipeline-fixture",
        version="v1",
        questions=tuple(available[qid] for qid in QUESTION_SCENARIOS[questions]),
    )
    payload = configuration.model_dump(mode="json", exclude={"execution_digest"})
    payload["configuration_id"] = "pipeline-fixture"
    payload["provenance"] = {}
    payload["execution_settings"]["question_set"] = question_set.model_dump(mode="json")
    return SecRetrievalConfiguration.model_validate(payload)


async def seed_prepared_scope(context: SimpleNamespace) -> tuple[RetrievedChunk, ...]:
    """Commit prepared document evidence without invoking chunking or retrieval.

    One transaction seeds completed processing/chunk/embedding rows with their
    exact policy snapshots, lifecycle timestamps and source hashes. Scope and
    packet publication/recovery remain real. Tests exercising lifecycle claims,
    ranking/top-K and full materialization use the raw-source fixture instead.
    """
    settings = context.settings
    async with context.factory() as session:
        research_job = await session.get(ResearchJob, context.job_id)
        assert research_job is not None and research_job.user_id == context.user_id
        assert research_job.sec_filing_processing_job_id is None
        documents = list(
            (
                await session.scalars(
                    select(SecFilingDocument)
                    .where(SecFilingDocument.id.in_(context.document_ids))
                    .order_by(SecFilingDocument.id)
                )
            ).all()
        )
        now = datetime.now(timezone.utc)
        processing = SecFilingProcessingJob(
            ticker=research_job.ticker,
            research_job_id=research_job.id,
            user_id=context.user_id,
            filing_selection_policy={
                **filing_selection_policy.model_dump(mode="json"),
                "as_of": research_job.created_at.isoformat(),
            },
            chunking_policy=settings.chunking_policy.model_dump(mode="json"),
            embedding_policy=settings.embedding_policy.model_dump(mode="json"),
            status=SecFilingProcessingJobStatus.COMPLETED,
            started_at=now,
            finished_at=now,
            selected_document_count=len(documents),
            processed_document_count=len(documents),
            chunk_count=len(documents),
            embedding_count=len(documents),
        )
        session.add(processing)
        await session.flush()
        research_job.sec_filing_processing_job_id = processing.id
        citations = []
        operations = []
        policy = settings.chunking_policy
        for document in documents:
            older = document.id != context.document_ids[0]
            sentence = (
                "OUTDATED revenue sources products customers."
                if older
                else "Revenue growth products customers competition market distribution."
            )
            # Two complete selectable spans allow a conflicting-evidence proposal.
            content = f"{sentence} {sentence}"
            session.add(
                SecFilingProcessingJobDocument(
                    processing_job_id=processing.id,
                    filing_document_id=document.id,
                    cik=document.cik,
                    accession_number=document.accession_number,
                    document_name=document.document_name,
                )
            )
            operation = RegulatoryFilingChunkingOperation(
                id=uuid4(),
                filing_document_id=document.id,
                chunker_policy_id=policy.policy_id,
                chunker_policy_version=policy.version,
                chunker_strategy=policy.strategy,
                chunker_tokenizer=policy.tokenizer,
                chunker_max_tokens=policy.max_tokens,
                chunker_overlap_tokens=policy.overlap_tokens,
                status=RegulatoryFilingChunkingOperationStatus.PENDING,
                attempt_count=0,
            )
            session.add(operation)
            operations.append(operation)
            chunk_id = f"pipeline-seed-{uuid4()}"
            metadata = {
                "document_id": document.id,
                "document_sha256": document.content_sha256,
                "chunk_content_sha256": sha256(content.encode()).hexdigest(),
                "filing_section": "business",
                "section_path": "item_1",
                "section_heading": "Business",
                "source_anchor": "item-1",
                "part": None,
                "item": "1",
                "document_page": None,
                "start_offset": 0,
                "end_offset": len(content),
            }
            session.add(
                RegulatoryFilingChunks(
                    chunk_id=chunk_id,
                    chunking_operation_id=operation.id,
                    filing_section="business",
                    section_path="item_1",
                    start_offset=0,
                    end_offset=len(content),
                    chunk_index=0,
                    chunk_content=content,
                    chunk_metadata=metadata,
                    chunker_policy_id=policy.policy_id,
                    chunker_policy_version=policy.version,
                )
            )
            vector = [1.0, 0.0] if older else [0.8, 0.6]
            embedding_policy = settings.embedding_policy
            session.add(
                RegulatoryFilingChunkEmbedding(
                    chunk_id=chunk_id,
                    embedding_policy_id=embedding_policy.policy_id,
                    embedding_policy_version=embedding_policy.version,
                    embedding_model=embedding_policy.model,
                    embedding_model_revision=embedding_policy.model_revision,
                    embedding_dimension=embedding_policy.embedding_dimension,
                    embedding_normalization=embedding_policy.normalization,
                    embedding_vector=vector
                    + [0.0] * (embedding_policy.embedding_dimension - 2),
                    embedding_status=RegulatoryFilingChunkEmbeddingStatus.COMPLETED,
                    attempt_count=1,
                    claimed_at=now,
                    started_at=now,
                    finished_at=now,
                    embedded_at=now,
                )
            )
            citations.append(
                RetrievedChunk(
                    chunk_id=chunk_id,
                    content=content,
                    score=0.8,
                    document_id=document.id,
                    filing_section="business",
                    section_heading="Business",
                    source_anchor="item-1",
                    source_url=document.source_url,
                    cik=document.cik,
                    accession_number=document.accession_number,
                    document_name=document.document_name,
                    form_type=document.form_type,
                    filing_date=document.filing_date,
                    operation_id=operation.id,
                    document_sha256=document.content_sha256,
                    chunking_policy_id=policy.policy_id,
                    chunking_policy_version=policy.version,
                    embedding_policy_id=settings.embedding_policy.policy_id,
                    embedding_policy_version=settings.embedding_policy.version,
                    embedding_model=settings.embedding_policy.model,
                    embedding_model_revision=settings.embedding_policy.model_revision,
                    section_path="item_1",
                    start_offset=0,
                    end_offset=len(content),
                    chunk_index=0,
                )
            )
        # Seed only the already-prepared boundary. Real scope publication and
        # packet recovery below verify this graph with every guard still active.
        await session.flush()
        # Publish each complete chunk set, as the publication guard requires.
        for operation in operations:
            operation.status = RegulatoryFilingChunkingOperationStatus.COMPLETED
            operation.attempt_count = operation.parser_attempt = 1
            operation.claimed_at = operation.started_at = now
            operation.finished_at = now
            operation.chunk_count = 1
            operation.parser_version = CURRENT_SEC_PARSER_RELEASE.parser_id
        await session.flush()
        await SecRetrievalScopeRepository(session).ensure_for_research_job(
            context.job_id, context.user_id
        )
        await session.commit()
    return tuple(citations)


async def seed_packet(
    context: SimpleNamespace, citations: tuple[RetrievedChunk, ...]
) -> PublishedEvidencePacket:
    """Publish complete method outcomes through the owned production repository."""
    async with context.factory() as session:
        configuration = await SecEvidencePacketRepository(
            session, context.factory
        ).get_pinned_configuration(context.job_id, context.user_id)
        assert configuration is not None
        outcomes = tuple(
            EvidenceQueryOutcome(
                query.query_id,
                tuple(
                    citation
                    for citation in citations
                    if method is SearchMethod.SEMANTIC
                    and citation.document_id == context.document_ids[0]
                    and (
                        query.filters.form_type is None
                        or citation.form_type == query.filters.form_type
                    )
                ),
                method,
            )
            for question in context.settings.question_set.questions
            for query in question.queries
            for method in context.settings.packet_policy.search_methods
        )
        packet = await SecEvidencePacketRepository(session, context.factory).publish(
            context.job_id,
            context.user_id,
            outcomes,
            configuration=configuration,
        )
    async with context.factory() as session:
        recovered = await SecEvidencePacketRepository(
            session, context.factory
        ).get_for_research_job(context.job_id, context.user_id)
        assert recovered == packet
    return packet
