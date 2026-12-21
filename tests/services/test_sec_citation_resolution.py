"""Resolve span citations through the pure per-question assessment boundary."""

from datetime import date
from hashlib import sha256
from uuid import UUID

import pytest

from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from app.services.research_jobs.question_assessment.contracts import QuestionAssessment
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    QuestionEvidence,
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.research_jobs.question_assessment.citations import (
    resolve_question_assessment,
    validate_cited_publication,
)
from sec_extraction_test_fixtures import cited_result, span_proposal, word_span_input


@pytest.fixture
def make_input(sec_retrieval_configuration):
    def build(
        *texts: str, section_offsets: tuple[int, ...] | None = None
    ) -> QuestionAssessmentInput:
        configuration = sec_retrieval_configuration
        policy = configuration.execution_settings.chunking_policy
        evidence = tuple(
            QuestionEvidence(
                evidence_ref=f"E{index + 1}",
                rrf_score=0.1,
                source=SelectedEvidenceSource(
                    chunk_id=f"chunk-{index + 1}",
                    operation_id=UUID(int=4),
                    content=text,
                    chunk_content_sha256=sha256(text.encode()).hexdigest(),
                    document_id=1,
                    document_sha256="a" * 64,
                    source_url="https://www.sec.gov/Archives/source.htm",
                    cik="0000320193",
                    accession_number="0000320193-25-000001",
                    document_name="source.htm",
                    form_type="10-K",
                    filing_date=date(2025, 2, 1),
                    reporting_period=date(2024, 12, 31),
                    filing_section="business",
                    section_path="item_1",
                    section_heading="Business",
                    source_anchor="item-1",
                    part=None,
                    item="1",
                    document_pages=(5,),
                    start_offset=section_offsets[index]
                    if section_offsets
                    else 100 + 10 * index,
                    end_offset=(
                        section_offsets[index] if section_offsets else 100 + 10 * index
                    )
                    + len(text),
                    chunk_index=index,
                    chunking_policy=policy,
                ),
            )
            for index, text in enumerate(texts)
        )
        return QuestionAssessmentInput(
            context=ResearchJobContext(
                research_job_id=UUID(int=1),
                owner_user_id=UUID(int=2),
                ticker="AAPL",
                packet_id=UUID(int=3),
                assessment_batch_id=UUID(int=7),
                question_execution_id=UUID(int=8),
                attempt_id=UUID(int=9),
            ),
            question=configuration.execution_settings.question_set.questions[0],
            question_set_id=configuration.execution_settings.question_set.set_id,
            question_set_version=configuration.execution_settings.question_set.version,
            question_set_digest=configuration.execution_settings.question_set.content_digest,
            processing_job_id=UUID(int=5),
            configuration_record_id=UUID(int=6),
            configuration_execution_digest=configuration.execution_digest,
            retrieval_scope_id=UUID(int=10),
            permitted_document_ids=(1,),
            chunking_policy=policy,
            selection_k=10,
            evidence=evidence,
        )

    return build


def quoted(excerpt: str, **passage_changes) -> dict:
    return {
        "status": "answered",
        "answer": "The disclosure answers the question.",
        "findings": [
            {
                "finding_ref": "F1",
                "statement": "The company reported this disclosure.",
                "passage_refs": ["P1"],
            }
        ],
        "passages": [
            {
                "passage_ref": "P1",
                "evidence_ref": "E1",
                "exact_excerpt": excerpt,
                **passage_changes,
            }
        ],
        "assessment_rationale": "The evidence addresses the pinned answer guidance.",
        "missing_information": [],
        "conflicts": [],
        "limitations": [],
    }


def resolve(
    question_input: QuestionAssessmentInput,
    proposal: dict,
    *,
    prepared_from: QuestionAssessmentInput | None = None,
) -> QuestionAssessment:
    """Cite quoted excerpts by word spans prepared from the original input."""
    original = prepared_from or question_input
    prepared = word_span_input(original)
    return resolve_question_assessment(
        question_input=question_input,
        proposal=span_proposal(original, prepared, proposal),
        prepared=prepared,
    )


def test_unicode_offsets_and_authoritative_provenance_survive_resolution(make_input):
    question_input = make_input("😀 Café é 中 | revenue €10\n")
    result = resolve(question_input, quoted("Café"))
    passage = result.passages[0]
    assert (passage.start_offset, passage.end_offset) == (2, 6)
    assert passage.coordinate_space == "stored_chunk_text_unicode_code_points"
    assert passage.source == question_input.evidence[0].source
    assert passage.assessment_id == result.assessment_id
    assert passage.packet_id == question_input.context.packet_id
    assert result.findings[0].passage_ids == (passage.passage_id,)
    assert result.findings[0].assessment_id == result.assessment_id
    assert result.context == question_input.context
    assert result.question == question_input.question
    assert result.input_digest == question_input.content_digest
    assert (
        len({result.assessment_id, passage.passage_id, result.findings[0].finding_id})
        == 3
    )


@pytest.mark.parametrize(
    "evidence_ref", ["unknown", "other-question:E1", "other-job:E1", "E2"]
)
def test_only_evidence_supplied_for_this_question_can_be_cited(
    make_input, evidence_ref
):
    question_input = make_input("Revenue $10")
    prepared = word_span_input(question_input)
    proposal = span_proposal(question_input, prepared, quoted("Revenue $10"))
    passage = proposal.passages[0].model_copy(update={"evidence_ref": evidence_ref})

    with pytest.raises(ValueError, match="supplied evidence"):
        resolve_question_assessment(
            question_input=question_input,
            proposal=proposal.model_copy(update={"passages": (passage,)}),
            prepared=prepared,
        )


@pytest.mark.parametrize(
    "change",
    ["job", "packet", "question", "url", "checksum", "offsets", "operation", "policy"],
)
def test_resolution_rejects_changed_recovered_input(make_input, change):
    original = question_input = make_input("Revenue $10")
    if change in {"job", "packet"}:
        field = "research_job_id" if change == "job" else "packet_id"
        context = question_input.context.model_copy(update={field: UUID(int=99)})
        question_input = question_input.model_copy(update={"context": context})
    elif change == "question":
        question = question_input.question.model_copy(update={"question_id": "other"})
        question_input = question_input.model_copy(update={"question": question})
    else:
        source = question_input.evidence[0].source
        changes = {
            "url": {"source_url": "https://www.sec.gov/other.htm"},
            "checksum": {"chunk_content_sha256": "b" * 64},
            "offsets": {"end_offset": 999},
            "operation": {"operation_id": UUID(int=99)},
            "policy": {
                "chunking_policy": source.chunking_policy.model_copy(
                    update={"version": "other"}
                )
            },
        }
        source = source.model_copy(update=changes[change])
        evidence = question_input.evidence[0].model_copy(update={"source": source})
        question_input = question_input.model_copy(update={"evidence": (evidence,)})
    with pytest.raises(ValueError):
        resolve(question_input, quoted("Revenue $10"), prepared_from=original)


@pytest.mark.parametrize("change", ["scope", "policy", "duplicate_source"])
def test_supplied_evidence_must_have_unambiguous_in_scope_provenance(
    make_input, change
):
    data = make_input("Revenue $10", "Margin 5%").model_dump()
    data["content_digest"] = ""
    if change == "scope":
        data["permitted_document_ids"] = (99,)
    elif change == "policy":
        data["evidence"][0]["source"]["chunking_policy"]["version"] = "other"
    else:
        data["evidence"][1]["source"] = data["evidence"][0]["source"]
    question_input = QuestionAssessmentInput.model_validate(data)
    with pytest.raises(ValueError, match="scope|policy|uplicate"):
        resolve(question_input, quoted("Revenue $10"))


@pytest.mark.parametrize(
    "change",
    [
        "empty_range",
        "wrong_range",
        "outside_range",
        "quotation",
        "passage_parent",
        "packet",
        "finding_parent",
        "dangling",
        "duplicate_finding",
        "duplicate_passage",
        "orphan",
        "status",
    ],
)
def test_validated_result_recovery_rejects_broken_ranges_and_relationships(
    make_input, change
):
    result = resolve(make_input("Revenue $10"), quoted("Revenue $10"))
    data = result.model_dump()
    passage = data["passages"][0]
    if change == "empty_range":
        passage["end_offset"] = passage["start_offset"]
    elif change == "wrong_range":
        passage["end_offset"] = 5
    elif change == "outside_range":
        passage["end_offset"] = 999
    elif change == "quotation":
        passage["exact_excerpt"] = "Revenue $11"
    elif change == "passage_parent":
        passage["assessment_id"] = UUID(int=99)
    elif change == "packet":
        passage["packet_id"] = UUID(int=99)
    elif change == "finding_parent":
        data["findings"][0]["assessment_id"] = UUID(int=99)
    elif change == "dangling":
        data["findings"][0]["passage_ids"] = (UUID(int=99),)
    elif change == "duplicate_finding":
        data["findings"] = (*data["findings"], data["findings"][0])
    elif change == "duplicate_passage":
        data["passages"] = (*data["passages"], passage)
    elif change == "orphan":
        data["passages"] = (*data["passages"], {**passage, "passage_id": UUID(int=99)})
    else:
        data["status"] = "partial"
    with pytest.raises(ValueError):
        QuestionAssessment.model_validate(data)


@pytest.mark.parametrize(
    "status, resolved",
    [("answered", True), ("partial", True), ("conflicting_evidence", False)],
)
def test_supported_partial_and_conflicting_judgments_keep_all_citations(
    make_input, status, resolved
):
    question_input = make_input("Revenue $10", "Revenue $20")
    data = quoted("Revenue $10")
    data["status"] = status
    data["missing_information"] = (
        () if status == "answered" else ("Prior-year comparison is missing.",)
    )
    data["passages"] = (
        *data["passages"],
        {"passage_ref": "P2", "evidence_ref": "E2", "exact_excerpt": "Revenue $20"},
    )
    data["conflicts"] = (
        {
            "description": "Different revenue values.",
            "passage_refs": ("P1", "P2"),
            "resolved": resolved,
            "explanation": "The agent judges the difference resolved by context."
            if resolved
            else "The agent cannot resolve the difference within the supplied context.",
        },
    )
    result = resolve(question_input, data)
    assert result.status == status
    assert result.conflicts[0].resolved == resolved
    assert result.conflicts[0].passage_ids == tuple(
        item.passage_id for item in result.passages
    )
    assert result.missing_information == data["missing_information"]
    assert QuestionAssessment.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize("texts", [(), ("Unrelated business disclosure.",)])
def test_insufficient_evidence_is_a_valid_completed_assessment(make_input, texts):
    question_input = make_input(*texts)
    proposal = {
        "status": "insufficient_evidence",
        "answer": None,
        "findings": [],
        "passages": [],
        "conflicts": [],
        "assessment_rationale": "The selected evidence does not address this question's answer guidance.",
        "missing_information": ["Evidence addressing the question."],
        "limitations": [
            "Only the supplied scope was assessed; this does not prove an absence of activity."
        ],
    }
    result = resolve(question_input, proposal)
    assert result.status == "insufficient_evidence"
    assert result.answer is None
    assert result.findings == result.passages == result.conflicts == ()
    assert result.assessment_rationale == proposal["assessment_rationale"]
    assert result.missing_information == tuple(proposal["missing_information"])
    assert result.limitations == tuple(proposal["limitations"])


def test_explicit_negative_disclosure_can_support_a_finding(make_input):
    excerpt = "We had no customer representing more than 10% of revenue."
    result = resolve(make_input(excerpt), quoted(excerpt))
    assert result.status == "answered"
    assert " ".join(item.exact_excerpt for item in result.passages) == excerpt


def test_cannot_invent_citations_for_empty_evidence(make_input):
    cited = make_input("Revenue $10")
    proposal = span_proposal(cited, word_span_input(cited), quoted("Revenue $10"))
    empty = make_input()

    with pytest.raises(ValueError, match="supplied evidence"):
        resolve_question_assessment(
            question_input=empty, proposal=proposal, prepared=word_span_input(empty)
        )


def test_cited_publication_rejects_results_that_differ_from_the_claim(
    make_input, subtests
):
    question_input = make_input("Revenue grew 20%")
    configuration = initial_configuration()
    assessment, audit = cited_result(
        question_input, quoted("Revenue grew 20%"), configuration.content_digest
    )
    accepted = {
        "question_input": question_input,
        "configuration": configuration,
        "assessment": assessment,
        "audit": audit,
    }
    passage = assessment.passages[0]
    wrong_source = passage.source.model_copy(update={"source_url": "https://x.test"})
    changes = {
        "empty_evidence": {"question_input": make_input()},
        "input": {
            "assessment": assessment.model_copy(update={"input_digest": "f" * 64})
        },
        "configuration": {
            "audit": audit.model_copy(update={"configuration_digest": "f" * 64})
        },
        "proposal": {
            "audit": audit.model_copy(
                update={"proposal": audit.proposal.model_copy(update={"answer": "No"})}
            )
        },
        "source": {
            "assessment": assessment.model_copy(
                update={
                    "passages": (passage.model_copy(update={"source": wrong_source}),)
                }
            )
        },
    }

    validate_cited_publication(**accepted)
    for change, overrides in changes.items():
        with subtests.test(change=change), pytest.raises(ValueError):
            validate_cited_publication(**{**accepted, **overrides})
