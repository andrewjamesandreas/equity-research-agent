"""Shared published SEC packet fixture for owned input and assessment tests."""

from datetime import date, datetime, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    RetrievedChunk,
)
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobWorkflowVersion,
)
from app.services.research_jobs.sec_evidence.retrieval import EvidenceQueryOutcome
from database.crud.documents.sec_evidence_packets import SecEvidencePacketRepository
from database.crud.documents.sec_question_inputs import (
    QuestionAssessmentInputRepository,
)
from database.crud.documents.sec_retrieval_scopes import SecRetrievalScopeRepository
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.documents.models import (
    RegulatoryFilingChunkingOperation,
    RegulatoryFilingChunkingOperationStatus,
    RegulatoryFilingChunks,
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    QuestionExecutionLimits,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from sec_extraction_test_fixtures import saved_word_spans


@pytest.fixture
def assessment_configuration():
    span = initial_configuration()
    return AssessmentConfiguration(
        configuration_id=span.configuration_id,
        version=span.version,
        citation=span.citation,
        output_schema=span.output_schema,
        prompt="Assess the pinned research question from supplied evidence.",
        instructions="Use the question and its answer guidance. Cite only supplied evidence.",
        model_alias="question-model",
        provider_route="litellm/openai",
        provider_capacity_policy_id="sec-question-provider/v1",
        resolved_model_identity=None,
        model_settings={"temperature": 0},
        schema_version=span.schema_version,
        validator_version=span.validator_version,
        execution_limits=QuestionExecutionLimits(
            max_requests=2,
            max_input_tokens=8000,
            max_output_tokens=2000,
            max_batch_requests=100,
            max_batch_input_tokens=100_000,
            max_batch_output_tokens=20_000,
            output_retries=1,
            timeout_seconds=60,
            max_concurrency=10,
        ),
    )


@pytest.fixture
def assessment_repository(get_session):
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    return QuestionAssessmentRepository(get_session, sessions)


@pytest.fixture
def research_job_workflow_version():
    return ResearchJobWorkflowVersion.LEGACY_GRAPH_V1


@pytest.fixture
async def published_input(
    get_session,
    sec_retrieval_configuration,
    request,
    research_job_workflow_version,
):
    scenario = getattr(request, "param", "full")
    return await _publish_input(
        get_session,
        sec_retrieval_configuration,
        scenario,
        workflow_version=research_job_workflow_version,
    )


async def _publish_input(
    session,
    sec_retrieval_configuration,
    scenario,
    *,
    workflow_version=ResearchJobWorkflowVersion.LEGACY_GRAPH_V1,
):
    payload = sec_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["configuration_id"] = f"question-input-{uuid4()}"
    settings = payload["execution_settings"]
    settings.pop("latest_filings", None)
    if scenario == "pinned":
        settings["latest_filings"] = {"per_form": {"10-K": 1}}
    settings["evidence_selection"] = {"k": 2 if scenario == "multi" else 1}
    settings["keyword_policy"] = None
    settings["question_set"] = QuestionSet.model_validate(
        {
            "set_id": "input-test",
            "version": "v1",
            "questions": [
                {
                    "question_id": "revenue",
                    "category": "business",
                    "research_question": "Where does revenue come from?",
                    "answer_guidance": "Describe the reporting period.",
                    "queries": [
                        {
                            "question_id": "revenue",
                            "query_id": "revenue-query",
                            "query": "revenue sources",
                            "result_limit": 3,
                        }
                    ],
                }
            ],
        }
    ).model_dump(mode="json")
    if scenario == "recovery":
        settings["question_set"].pop("content_digest", None)
        for question_id in ("risk", "outlook"):
            settings["question_set"]["questions"].append(
                {
                    "question_id": question_id,
                    "category": "business",
                    "research_question": f"What is the {question_id}?",
                    "queries": [
                        {
                            "question_id": question_id,
                            "query_id": f"{question_id}-query",
                            "query": question_id,
                            "result_limit": 1,
                        }
                    ],
                }
            )
    configuration = SecRetrievalConfiguration.model_validate(payload)
    record = await SecRetrievalConfigurationRepository(session).register(
        configuration, owner_user_id=None
    )
    user = UserTable(
        username=f"input-{uuid4().hex[:8]}",
        email=f"{uuid4()}@test.test",
        hashed_password="test",
    )
    session.add(user)
    await session.flush()
    job = ResearchJob(
        user_id=user.id,
        ticker="AAPL",
        sec_retrieval_configuration_id=record.id,
        workflow_version=workflow_version,
    )
    session.add(job)
    await session.flush()
    policy = configuration.execution_settings.chunking_policy
    embedding = configuration.execution_settings.embedding_policy
    processing = SecFilingProcessingJob(
        research_job_id=job.id,
        ticker=job.ticker,
        filing_selection_policy={},
        chunking_policy=policy.model_dump(mode="json"),
        embedding_policy=embedding.model_dump(mode="json"),
        status=SecFilingProcessingJobStatus.COMPLETED,
        selected_document_count=1,
    )
    session.add(processing)
    await session.flush()
    job.sec_filing_processing_job_id = processing.id
    now = datetime.now(timezone.utc)
    document = SecFilingDocument(
        object_key=f"input/{uuid4()}",
        object_uri="s3://evidence/filing.htm",
        content_sha256="a" * 64,
        content_length=100,
        content_type="text/html",
        source_url="https://www.sec.gov/Archives/filing.htm",
        downloaded_at=now,
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="filing.htm",
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        submission_metadata={
            "report_date": "2024-12-31",
            "acceptance_date_time": "2025-02-01T12:00:00Z",
        },
    )
    session.add(document)
    await session.flush()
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
    await session.flush()
    content = "Revenue grew 20%"
    chunk = RegulatoryFilingChunks(
        chunk_id=f"input-{uuid4()}",
        chunking_operation_id=operation.id,
        filing_section="business",
        section_path="item_1",
        start_offset=5,
        end_offset=21,
        chunk_index=0,
        chunk_content=content,
        citation_spans=saved_word_spans(
            content=content,
            document_sha256=document.content_sha256,
            chunk_sha256=sha256(content.encode()).hexdigest(),
            section_path="item_1",
        ),
        chunker_policy_id=policy.policy_id,
        chunker_policy_version=policy.version,
        chunk_metadata={
            "document_id": document.id,
            "document_sha256": document.content_sha256,
            "filing_section": "business",
            "section_path": "item_1",
            "part": None,
            "item": "1",
            "section_heading": "Business",
            "source_anchor": "item-1",
            "document_page": None,
            "start_offset": 5,
            "end_offset": 21,
            "chunk_content_sha256": sha256(content.encode()).hexdigest(),
            "filing_report_date": "2025-02-01",
        },
    )
    session.add(chunk)
    await session.flush()
    # Publish the complete chunk set, as the publication guard requires.
    operation.status = RegulatoryFilingChunkingOperationStatus.COMPLETED
    operation.attempt_count = operation.parser_attempt = 1
    operation.claimed_at = operation.started_at = now
    operation.finished_at = now
    operation.chunk_count = 1
    operation.parser_version = CURRENT_SEC_PARSER_RELEASE.parser_id
    await session.flush()
    citation = RetrievedChunk(
        chunk_id=chunk.chunk_id,
        content=content,
        score=0.9,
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
        embedding_policy_id=embedding.policy_id,
        embedding_policy_version=embedding.version,
        embedding_model=embedding.model,
        embedding_model_revision=embedding.model_revision,
        section_path="item_1",
        start_offset=5,
        end_offset=21,
        chunk_index=0,
    )
    citations = (citation,)
    if scenario == "multi":
        content = "FY2024 revenue was $120m"
        second = RegulatoryFilingChunks(
            chunk_id=f"input-{uuid4()}",
            chunking_operation_id=operation.id,
            filing_section="business",
            section_path="item_1",
            start_offset=30,
            end_offset=30 + len(content),
            chunk_index=1,
            chunk_content=content,
            citation_spans=saved_word_spans(
                content=content,
                document_sha256=document.content_sha256,
                chunk_sha256=sha256(content.encode()).hexdigest(),
                section_path="item_1",
            ),
            chunker_policy_id=policy.policy_id,
            chunker_policy_version=policy.version,
            chunk_metadata={
                **chunk.chunk_metadata,
                "start_offset": 30,
                "end_offset": 30 + len(content),
                "chunk_content_sha256": sha256(content.encode()).hexdigest(),
            },
        )
        session.add(second)
        operation.chunk_count = 2
        await session.flush()
        citations = (
            citation,
            citation.model_copy(
                update={
                    "chunk_id": second.chunk_id,
                    "content": content,
                    "score": 0.8,
                    "start_offset": second.start_offset,
                    "end_offset": second.end_offset,
                    "chunk_index": 1,
                }
            ),
        )
    await session.flush()
    if scenario == "pinned":
        await SecRetrievalScopeRepository(session).ensure_for_research_job(
            job.id, user.id
        )
    sessions = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    packet = await SecEvidencePacketRepository(session, sessions).publish(
        job.id,
        user.id,
        (
            EvidenceQueryOutcome(
                "revenue-query", () if scenario == "empty" else citations
            ),
            *(
                (
                    EvidenceQueryOutcome("risk-query", ()),
                    EvidenceQueryOutcome("outlook-query", citations),
                )
                if scenario == "recovery"
                else ()
            ),
        ),
        configuration=record,
    )
    return (
        QuestionAssessmentInputRepository(session, sessions),
        job,
        packet,
        chunk,
        document,
    )
