"""Owned assessment completions for empty, cited and full publication scenarios."""

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy.ext.asyncio import AsyncSession
import pytest
from app.services.research_jobs.question_assessment import citations
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.execution_records import (
    AssessmentOrigin,
    EmptyEvidenceCompletion,
    ModelCompletion,
    QuestionExecutionStatus,
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.contracts import (
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.inputs import (
    ResearchJobContext,
    SelectedEvidenceSource,
    assemble_question_input,
)
from app.services.documents.regulatory_filings.policies import ChunkingPolicy
from database.crud.question_assessment.question_assessments import (
    CompletedQuestionAssessment,
    PinnedAssessmentBatch,
    QuestionExecutionRecord,
)
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionCitedPassage,
    QuestionEvidenceFinding,
    QuestionExecution,
    QuestionExecutionAttempt,
    QuestionFindingPassage,
)
from claim_helpers import completion_token
from sec_extraction_test_fixtures import cited_result, span_completion

SUPPORTED_VERSIONS = citations.SUPPORTED_ASSESSMENT_VERSIONS


def fixture_proposal(question_id: str) -> dict:
    """Retain the original cited judgments, quoted, for owned-API and seeded setup."""
    if question_id == "outlook":
        return {
            "status": "conflicting_evidence",
            "answer": None,
            "assessment_rationale": "The selected statements do not establish the outlook.",
            "missing_information": ["Comparable outlook disclosures are missing."],
            "limitations": ["Only selected evidence is available."],
            "findings": [],
            "passages": [
                {
                    "passage_ref": "first",
                    "evidence_ref": "E1",
                    "exact_excerpt": "Revenue",
                },
                {"passage_ref": "second", "evidence_ref": "E1", "exact_excerpt": "20%"},
            ],
            "conflicts": [
                {
                    "description": "The disclosures cannot be reconciled.",
                    "passage_refs": ["first", "second"],
                    "resolved": False,
                    "explanation": "The supplied evidence lacks a comparable outlook.",
                },
            ],
        }
    if question_id == "revenue":
        return {
            "status": "partial",
            "answer": "Revenue grew 20%.",
            "assessment_rationale": "Growth is stated, but its reporting period is absent.",
            "missing_information": ["Reporting period is missing."],
            "limitations": ["Only selected evidence is available."],
            "conflicts": [],
            "findings": [
                {
                    "finding_ref": "growth-finding",
                    "statement": "Revenue grew 20%.",
                    "passage_refs": ["growth"],
                },
            ],
            "passages": [
                {
                    "passage_ref": "growth",
                    "evidence_ref": "E1",
                    "exact_excerpt": "Revenue grew 20%",
                },
            ],
        }
    raise ValueError(f"No cited fixture proposal for {question_id}")


async def complete_cited(repository, inputs, job, batch, question_id, proposal):
    """Complete through the public repository with an explicit accepted proposal."""
    question_input = await inputs.get_for_research_job(job.id, job.user_id, question_id)
    assessment, audit = cited_result(
        question_input, proposal, batch.configuration_digest
    )
    return await repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        question_id,
        claim_token=await completion_token(
            repository, job.id, job.user_id, batch.id, question_id
        ),
        assessment=assessment,
        audit=audit,
    )


async def complete_batch_with_api(
    published_input, assessment_repository, assessment_configuration
):
    inputs, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    if (
        len(batch.question_set.questions) == 1
        and not packet.selected_evidence["revenue"]
    ):
        revenue = await assessment_repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=await completion_token(
                assessment_repository, job.id, job.user_id, batch.id, "revenue"
            ),
        )
        return job, batch, (revenue,)
    if len(batch.question_set.questions) > 1:
        outlook = await complete_cited(
            assessment_repository,
            inputs,
            job,
            batch,
            "outlook",
            fixture_proposal("outlook"),
        )
        risk = await assessment_repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "risk",
            claim_token=await completion_token(
                assessment_repository, job.id, job.user_id, batch.id, "risk"
            ),
        )
    revenue = await complete_cited(
        assessment_repository,
        inputs,
        job,
        batch,
        "revenue",
        fixture_proposal("revenue"),
    )
    if len(batch.question_set.questions) == 1:
        return job, batch, (revenue,)
    return job, batch, (revenue, risk, outlook)


@pytest.fixture
async def completed_batch(
    published_input, assessment_repository, assessment_configuration
):
    return await complete_batch_with_api(
        published_input, assessment_repository, assessment_configuration
    )


def _fixture_source(chunk, document, chunking_policy):
    """Describe the published fixture's actual chunk and original SEC provenance."""
    metadata = chunk.chunk_metadata
    return SelectedEvidenceSource(
        chunk_id=chunk.chunk_id,
        operation_id=chunk.chunking_operation_id,
        content=chunk.chunk_content,
        chunk_content_sha256=metadata["chunk_content_sha256"],
        document_id=document.id,
        document_sha256=document.content_sha256,
        source_url=document.source_url,
        cik=document.cik,
        accession_number=document.accession_number,
        document_name=document.document_name,
        form_type=document.form_type,
        filing_date=document.filing_date,
        reporting_period=date.fromisoformat(
            document.submission_metadata["report_date"]
        ),
        filing_section=metadata["filing_section"],
        section_path=metadata["section_path"],
        section_heading=metadata["section_heading"],
        source_anchor=metadata["source_anchor"],
        part=metadata["part"],
        item=metadata["item"],
        document_pages=tuple(metadata["document_page"] or ()),
        start_offset=chunk.start_offset,
        end_offset=chunk.end_offset,
        chunk_index=chunk.chunk_index,
        chunking_policy=chunking_policy,
    )


async def seed_completed_batch(
    session: AsyncSession,
    published_input,
    configuration: AssessmentConfiguration,
    chunking_policy: ChunkingPolicy,
):
    """Build downstream preconditions with live guards; the caller commits.

    Pure public contracts validate inputs and resolve citations. Real complete-set
    publication subsequently verifies every seeded record against owned sources.
    This replaces upstream claim orchestration, never the memo operation tested.
    """
    _, job, packet, chunk, document = published_input
    input_context = ResearchJobContext(
        research_job_id=job.id,
        owner_user_id=job.user_id,
        ticker=job.ticker,
        packet_id=packet.id,
    )
    batch_id = uuid4()
    context = input_context.model_copy(update={"assessment_batch_id": batch_id})
    batch = PinnedAssessmentBatch(
        batch_id,
        context,
        packet.question_set,
        configuration,
        configuration.content_digest,
    )
    session.add(
        QuestionAssessmentBatch(
            id=batch_id,
            research_job_id=job.id,
            packet_id=packet.id,
            question_set_digest=packet.question_set.content_digest,
            question_set_snapshot=packet.question_set.model_dump(mode="json"),
            configuration_digest=configuration.content_digest,
            configuration_snapshot=configuration.model_dump(mode="json"),
            run_context=context.model_dump(mode="json"),
        )
    )
    await session.flush()
    source = _fixture_source(chunk, document, chunking_policy)
    completed = {}
    attempts, assessments, passages, findings, supports = [], [], [], [], []
    # Match the API fixture's deliberately different completion/question order.
    questions = sorted(
        packet.question_set.questions,
        key=lambda question: {"outlook": 0, "risk": 1, "revenue": 2}[
            question.question_id
        ],
    )
    for question in questions:
        question_input = assemble_question_input(
            context=input_context,
            packet=packet,
            question_id=question.question_id,
            sources=(source,),
            permitted_document_ids=(document.id,),
            chunking_policy=chunking_policy,
        )
        execution_id, attempt_id, token = uuid4(), uuid4(), uuid4()
        run_context = context.model_copy(
            update={"question_execution_id": execution_id, "attempt_id": attempt_id}
        )
        now = datetime.now(timezone.utc)
        expires = now + timedelta(
            seconds=configuration.execution_limits.timeout_seconds + 30
        )
        proposal = (
            fixture_proposal(question.question_id) if question_input.evidence else None
        )
        origin = (
            AssessmentOrigin.MODEL
            if proposal
            else AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE
        )
        messages = (
            ({"kind": "response", "content": "Retained assessment"},)
            if proposal
            else None
        )
        usage = {"input_tokens": 100, "output_tokens": 20} if proposal else None
        prepared_citation = passage_ref_mapping = None
        if proposal is None:
            result = assess_empty_evidence(question_input)
        else:
            proposal, result, prepared_citation, passage_ref_mapping = span_completion(
                question_input, proposal
            )
        if proposal is not None:
            result = result.model_copy(update={"context": run_context})
        assessment_id = result.assessment_id if proposal else uuid4()
        session.add(
            QuestionExecution(
                id=execution_id,
                batch_id=batch_id,
                question_id=question.question_id,
                attempt_id=attempt_id,
                status=QuestionExecutionStatus.COMPLETED,
                origin=origin,
                input_digest=question_input.content_digest,
                input_snapshot=question_input.model_dump(mode="json"),
                run_context=run_context.model_dump(mode="json"),
                started_at=now,
                completed_at=now,
                model_messages=list(messages) if messages else None,
                model_usage=usage,
                proposal_snapshot=proposal.model_dump(mode="json")
                if proposal
                else None,
                prepared_citation_snapshot=prepared_citation,
                passage_ref_mapping=passage_ref_mapping,
                claim_token=token,
                claim_expires_at=expires,
                attempts_snapshot=[],
            )
        )
        attempts.append(
            QuestionExecutionAttempt(
                id=attempt_id,
                execution_id=execution_id,
                token=token,
                status="completed",
                started_at=now,
                expires_at=expires,
                finished_at=now,
            )
        )
        assessments.append(
            QuestionAssessment(
                id=assessment_id,
                batch_id=batch_id,
                question_id=question.question_id,
                execution_id=execution_id,
                status=result.status,
                output_snapshot=result.model_dump(mode="json"),
            )
        )
        for index, passage in enumerate(result.passages):
            passages.append(
                QuestionCitedPassage(
                    id=passage.passage_id,
                    assessment_id=assessment_id,
                    position=index,
                    packet_id=passage.packet_id,
                    chunk_id=passage.source.chunk_id,
                    chunking_operation_id=passage.source.operation_id,
                    document_id=passage.source.document_id,
                    snapshot=passage.model_dump(mode="json"),
                )
            )
        for index, finding in enumerate(result.findings):
            findings.append(
                QuestionEvidenceFinding(
                    id=finding.finding_id,
                    assessment_id=assessment_id,
                    position=index,
                    snapshot=finding.model_dump(mode="json"),
                )
            )
            supports.extend(
                QuestionFindingPassage(
                    finding_id=finding.finding_id,
                    passage_id=passage_id,
                    assessment_id=assessment_id,
                    position=position,
                )
                for position, passage_id in enumerate(finding.passage_ids)
            )
        completed[question.question_id] = CompletedQuestionAssessment(
            assessment_id,
            QuestionExecutionRecord(
                id=execution_id,
                attempt_id=attempt_id,
                context=run_context,
                input=question_input,
                origin=origin,
                outcome=EmptyEvidenceCompletion(started_at=now, completed_at=now)
                if proposal is None
                else ModelCompletion(
                    call=SuccessfulQuestionExecution(
                        configuration_digest=configuration.content_digest,
                        proposal=proposal,
                        prepared_citation=prepared_citation,
                        passage_ref_mapping=passage_ref_mapping,
                        model_messages=messages,
                        model_usage=usage,
                        started_at=now,
                        completed_at=now,
                    )
                ),
            ),
            result,
        )
    await session.flush()
    session.add_all([*attempts, *assessments])
    await session.flush()
    session.add_all([*passages, *findings])
    await session.flush()
    session.add_all(supports)
    await session.flush()
    return (
        job,
        batch,
        tuple(completed[q.question_id] for q in packet.question_set.questions),
    )
