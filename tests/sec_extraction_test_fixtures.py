"""Provider isolation, word-span citations and pinned schemas for extraction tests."""

import json
import re
from pathlib import Path
from datetime import datetime, timezone
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

import pytest
from pydantic import TypeAdapter
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from redis.asyncio import Redis

from app.config.settings import settings
from app.services.documents.sec_edgar.chunk_citation_spans import (
    VERSION as STRUCTURAL_VERSION,
    ChunkCitationSpans,
    StructuralSpan,
)
from app.services.research_jobs.question_assessment.citations import (
    ANSWER_FORMS,
    local_passage_mapping,
    resolve_question_assessment,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from evaluation.sec_extraction.configuration import review_configuration
from evaluation.sec_extraction.plan import (
    EvaluationPlan,
    EvaluationRequest,
    plan_evaluation,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from app.services.research_jobs.question_assessment.execution_records import (
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    prepare_span_input,
    saved_span_input,
)


def saved_v1_configuration(
    configuration: AssessmentConfiguration,
) -> AssessmentConfiguration:
    """Pin a configuration as a v1 batch saved it, with docstring descriptions."""
    data = configuration.model_dump(mode="json", exclude={"content_digest"})
    return AssessmentConfiguration.model_validate(
        {
            **data,
            "schema_version": "span-assessment/v1",
            "output_schema": ANSWER_FORMS["span-assessment/v1"].schema,
        }
    )


def saved_v1_reviewer(assessment: AssessmentConfiguration) -> ModelConfiguration:
    """Pin the retired v1 claim grader as saved v1 reports recorded it."""
    data = review_configuration(assessment).model_dump(
        mode="json", exclude={"content_digest"}
    )
    return ModelConfiguration.model_validate(
        {
            **data,
            "version": "v1",
            "instructions": "List and judge every factual claim against the evidence.",
            "schema_version": "extraction-review/v1",
            "validator_version": "extraction-review-rubric/v1",
        }
    )


def supported_finding_review(packet: dict) -> dict:
    """Return a passing v2 finding review for one rendered review packet."""
    assessment = packet["assessment"]
    return {
        "findings": [
            {
                "finding_id": finding["finding_id"],
                "support": "supported",
                "evidence_excerpt_ids": finding["excerpt_ids"],
                "unrelated_excerpt_ids": [],
                "direction": "not_applicable",
                "delta": "not_applicable",
                "reason": "Disclosed by the cited excerpts.",
            }
            for finding in assessment["findings"]
        ],
        "answer": {
            "coverage": "complete" if assessment["answer"] else "not_applicable",
            "issues": [],
            "reason": "Supported findings cover the question.",
        },
        "qualifiers": [
            {"key": key, "satisfied": True, "reason": "Retained."}
            for key in packet["required_qualifiers"]
        ],
        "gaps": [
            {"key": key, "satisfied": True, "reason": "Identified."}
            for key in packet["material_gaps"]
        ],
        "notes": "Actual result preserves the rubric.",
    }


@contextmanager
def isolated_question_provider() -> Iterator[None]:
    """Run real admission scripts while generating an immutable module fixture."""
    server = FakeServer()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            Redis, "from_url", lambda *args, **kwargs: FakeRedis(server=server)
        )
        patch.setattr(settings, "question_provider_requests_per_minute", 10_000)
        patch.setattr(settings, "question_provider_tokens_per_minute", 100_000_000)
        yield


def word_citation_spans(
    content: str, *, document_sha256: str, chunk_sha256: str, section_path: str
) -> ChunkCitationSpans:
    """Make every whitespace-separated word of one chunk a selectable span."""
    return ChunkCitationSpans(
        version=STRUCTURAL_VERSION,
        document_sha256=document_sha256,
        chunk_sha256=chunk_sha256,
        section_path=section_path,
        spans=tuple(
            StructuralSpan("nearby_text", word.start(), word.end(), word[0], 0)
            for word in re.finditer(r"\S+", content)
        ),
    )


def saved_word_spans(**chunk) -> dict:
    """Return the saved chunk JSON for ``word_citation_spans``."""
    return TypeAdapter(ChunkCitationSpans).dump_python(
        word_citation_spans(**chunk), mode="json"
    )


def word_span_input(question_input: QuestionAssessmentInput) -> PreparedCitationInput:
    """Prepare a span input in which every whitespace-separated word is selectable."""
    return prepare_span_input(
        question_input,
        {
            item.evidence_ref: word_citation_spans(
                item.source.content,
                document_sha256=item.source.document_sha256,
                chunk_sha256=item.source.chunk_content_sha256,
                section_path=item.source.section_path,
            )
            for item in question_input.evidence
        },
    )


def span_proposal(
    question_input: QuestionAssessmentInput,
    prepared: PreparedCitationInput,
    quoted: Mapping,
) -> ProposedSpanQuestionAssessment:
    """Cite each exact quotation of a JSON proposal by the word spans it overlaps."""
    assert prepared.manifest is not None
    contents = {
        item.evidence_ref: item.source.content for item in question_input.evidence
    }
    passages = []
    for passage in quoted["passages"]:
        content = contents[passage["evidence_ref"]]
        start = passage.get("start_offset")
        if start is None:
            start = content.index(passage["exact_excerpt"])
        end = start + len(passage["exact_excerpt"])
        passages.append(
            {
                "passage_ref": passage["passage_ref"],
                "evidence_ref": passage["evidence_ref"],
                "span_ids": [
                    span.span_id
                    for span in prepared.manifest.spans
                    if span.selectable
                    and span.evidence_ref == passage["evidence_ref"]
                    and span.start_offset < end
                    and start < span.end_offset
                ],
            }
        )
    return ProposedSpanQuestionAssessment.model_validate(
        {**quoted, "passages": passages}
    )


def span_completion(question_input, proposal: dict):
    """Cite each fixture excerpt by the one-word spans that it covers.

    Returns the span proposal, its resolved assessment and the saved preparation
    and passage mapping a span-cited completion retains.
    """
    prepared = word_span_input(question_input)
    span_proposal_ = span_proposal(question_input, prepared, proposal)
    result = resolve_question_assessment(
        question_input=question_input,
        proposal=span_proposal_,
        prepared=prepared,
    )
    mapping = local_passage_mapping(
        question_input=question_input,
        proposal=span_proposal_,
        assessment=result,
        prepared=prepared,
    )
    return span_proposal_, result, saved_span_input(prepared), mapping


def cited_result(question_input, proposal: dict, configuration_digest, **audit):
    """Resolve a quoted fixture proposal into a span-cited result and its audit."""
    span_proposal_, assessment, prepared_citation, mapping = span_completion(
        question_input, proposal
    )
    now = datetime.now(timezone.utc)
    audit = {
        "model_messages": ({"kind": "response", "content": "Retained assessment"},),
        "model_usage": {"input_tokens": 100, "output_tokens": 20},
        "started_at": now,
        "completed_at": now,
        **audit,
    }
    return assessment, SuccessfulQuestionExecution(
        configuration_digest=configuration_digest,
        proposal=span_proposal_,
        prepared_citation=prepared_citation,
        passage_ref_mapping=mapping,
        **audit,
    )


def word_span_inputs(fixtures) -> dict[str, PreparedCitationInput]:
    """Prepare word-span inputs for every reviewed case with selected evidence."""
    return {
        case.case_id: word_span_input(case.question_input())
        for case in fixtures.cases
        if case.question_input().evidence
    }


def reference_span_proposal(case) -> ProposedSpanQuestionAssessment:
    """Cite a reviewed case's reference answer by its word spans."""
    question_input = case.question_input()
    return span_proposal(
        question_input,
        word_span_input(question_input),
        case.reference_proposal.model_dump(mode="json"),
    )


def prepared_inputs_file(directory: Path, fixtures) -> str:
    """Write ``--prepared-inputs`` word spans for every selected evidence case."""
    path = directory / "prepared-inputs.json"
    path.write_text(
        json.dumps(
            {
                case_id: saved_span_input(prepared)
                for case_id, prepared in word_span_inputs(fixtures).items()
            }
        )
    )
    return str(path)


def evaluation_plan(fixtures, assessment, prices, **request) -> EvaluationPlan:
    """Plan a new run from in-memory test inputs, preflight included."""
    return plan_evaluation(
        EvaluationRequest(
            fixtures=fixtures, assessment=assessment, prices=prices, **request
        )
    )
