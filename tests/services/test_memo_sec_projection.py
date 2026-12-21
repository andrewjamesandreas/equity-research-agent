"""Exercise the detached SEC writer view using synthetic saved question audits."""

import asyncio
from contextlib import asynccontextmanager
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import test_research_memo_inputs as saved_inputs

from evaluation.sec_extraction.fixtures import (
    load_reviewed_fixtures,
)
from app.services.documents.sec_edgar.chunk_citation_spans import (
    ChunkCitationSpans,
    VERSION,
)
from app.services.research_jobs.question_assessment.execution_records import (
    AssessmentOrigin,
    EmptyEvidenceCompletion,
    ModelCompletion,
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
    CompleteAssessmentSet,
    QuestionAssessment,
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.citations import (
    local_passage_mapping,
    resolve_question_assessment,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    prepare_span_input,
    saved_span_input,
)
from app.services.research_jobs.research_memo.writer import (
    run_memo_writer,
    write_memo,
)
from app.services.research_jobs.research_memo.execution_limits import MemoExecutionError
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
)
from app.services.research_jobs.research_memo.inputs import (
    assemble_financial_memo_input,
    assemble_memo_input,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.request import (
    load_sec_projection,
    preloaded_sec_excerpts,
    project_sec_evidence,
    session_sec_excerpts,
)
from database.crud.question_assessment.question_assessments import (
    CompletedQuestionAssessment,
    QuestionAssessmentRepository,
    QuestionExecutionRecord,
)


complete_set = saved_inputs.complete_set
financial_set = saved_inputs.financial_set
SAVED_AT = datetime(2026, 1, 2, tzinfo=timezone.utc)


def _with_call(execution, **changes):
    """Return the record with its model call audit changed, without validation."""
    call = execution.model_call.model_copy(update=changes)
    return replace(execution, outcome=ModelCompletion(call=call))


@pytest.fixture(scope="module")
def memo_case():
    """Build two span audits sharing local IDs and one empty assessment."""
    case = load_reviewed_fixtures(
        Path(__file__).parents[1] / "fixtures/sec_extraction/fixtures.yaml"
    ).cases[0]
    text = "Dollars in millions. iPhone sales were $42. Services includes deferred revenue."
    completed, assessments = [], []
    for index, evidence in enumerate(((text,), (text,), ())):
        question = case.model_copy(
            update={"case_id": f"q{index}", "evidence": evidence}
        ).question_input()
        question = type(question).model_validate(
            {
                **question.model_dump(exclude={"content_digest"}),
                "context": question.context.model_copy(update={"ticker": "AAPL"}),
            }
        )
        context = question.context.model_copy(
            update={"assessment_batch_id": UUID(int=10)}
        )
        execution = QuestionExecutionRecord(
            uuid4(),
            uuid4(),
            context,
            question,
            AssessmentOrigin.MODEL
            if evidence
            else AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE,
            EmptyEvidenceCompletion(started_at=SAVED_AT, completed_at=SAVED_AT),
        )
        if evidence:
            source = question.evidence[0].source
            citation_spans = ChunkCitationSpans(
                version=VERSION,
                document_sha256=source.document_sha256,
                chunk_sha256=source.chunk_content_sha256,
                section_path=source.section_path,
                spans=(),
            )
            prepared = prepare_span_input(question, {"E1": citation_spans})
            proposal = ProposedSpanQuestionAssessment.model_validate(
                {
                    "status": "answered",
                    "answer": "iPhone sales were $42 million.",
                    "assessment_rationale": "The row and units give the figure.",
                    "findings": [
                        {
                            "finding_ref": "F1",
                            "statement": "iPhone sales were $42 million.",
                            "passage_refs": ["P1"],
                        },
                        {
                            "finding_ref": "F2",
                            "statement": "Services includes deferred revenue.",
                            "passage_refs": ["P1", "P2"],
                        },
                    ],
                    "passages": [
                        {
                            "passage_ref": "P1",
                            "evidence_ref": "E1",
                            "span_ids": ["E1-S2", "E1-S1"],
                        },
                        {
                            "passage_ref": "P2",
                            "evidence_ref": "E1",
                            "span_ids": ["E1-S3"],
                        },
                    ],
                    "conflicts": [
                        {
                            "description": "The figures describe different segments.",
                            "passage_refs": ["P1", "P2"],
                            "resolved": True,
                            "explanation": "The qualification covers Services.",
                        }
                    ],
                    "missing_information": [],
                    "limitations": [],
                }
            )
            args = dict(
                question_input=question,
                prepared=prepared,
                proposal=proposal,
            )
            result = resolve_question_assessment(**args).model_copy(
                update={"context": context}
            )
            call = SuccessfulQuestionExecution(
                configuration_digest="d" * 64,
                proposal=proposal,
                prepared_citation=saved_span_input(prepared),
                passage_ref_mapping=local_passage_mapping(**args, assessment=result),
                model_messages=({"kind": "response"},),
                started_at=SAVED_AT,
                completed_at=SAVED_AT,
            )
            execution = replace(execution, outcome=ModelCompletion(call=call))
            assessment = result
        else:
            result = assess_empty_evidence(question)
            assessment = QuestionAssessment(
                assessment_id=uuid4(),
                context=context,
                question=question.question,
                input_digest=question.content_digest,
                **result.model_dump(),
            )
        assessments.append(assessment)
        completed.append(
            CompletedQuestionAssessment(assessment.assessment_id, execution, result)
        )
    ready = CompleteAssessmentSet(
        id=uuid4(),
        context=context,
        question_set_digest="c" * 64,
        configuration_digest="d" * 64,
        assessments=assessments,
    )
    inputs = assemble_memo_input(
        ready,
        research_job_id=context.research_job_id,
        user_id=context.owner_user_id,
        batch_id=context.assessment_batch_id,
        assessment_set_id=ready.id,
    )
    return inputs, tuple(completed)


def test_saved_spans_render_once_in_source_order_with_distinct_memo_labels(memo_case):
    """Keep shared groups, scoped aliases, qualifications and empty judgments."""
    inputs, completed = memo_case
    view = project_sec_evidence(inputs, completed)
    first, second, empty = view.assessments
    assert list(first["span_excerpts"].items()) == [
        ("E1-S1", "Dollars in millions."),
        ("E1-S2", "iPhone sales were $42."),
        ("E1-S3", "Services includes deferred revenue."),
    ]
    assert first["findings"][1]["passage_refs"] == ["P1", "P2"]
    assert first["findings"][0]["citation_labels"] == ["Q1.E1-S2", "Q1.E1-S1"]
    assert second["findings"][0]["citation_labels"] == ["Q2.E1-S2", "Q2.E1-S1"]
    assert first["conflicts"][0]["citation_labels"] == [
        "Q1.E1-S2",
        "Q1.E1-S1",
        "Q1.E1-S3",
    ]
    first_row = inputs.allowed_passages[view.passage_id_by_label["Q1.E1-S2"]]
    assert str(first_row.passage_id) == first["passage_uuid_by_span_id"]["E1-S2"]
    assert (
        first_row.exact_excerpt
        == first_row.source.content[first_row.start_offset : first_row.end_offset]
        == "iPhone sales were $42."
    )
    assert first_row.passage_id != view.passage_id_by_label["Q2.E1-S2"]
    assert empty["status"] == "insufficient_evidence" and empty["missing_information"]
    assert empty["span_excerpts"] == {}
    # The writer prompt dumps these entries without sorting keys.
    for entry, assessment in zip(view.assessments, inputs.assessments, strict=True):
        assert list(entry) == [
            *assessment.model_dump(exclude={"passage_ids"}),
            "span_excerpts",
            "passage_uuid_by_span_id",
            "passage_groups",
            "citation_label_prefix",
        ]
    assert list(first["findings"][0])[-4:] == [
        "statement",
        "passage_refs",
        "citation_labels",
        "finding_ref",
    ]
    assert list(first["conflicts"][0])[-3:] == [
        "explanation",
        "passage_refs",
        "citation_labels",
    ]


def test_projection_rejects_another_questions_audit(memo_case):
    """An identical local span label in another execution cannot supply evidence."""
    inputs, (first, second, empty) = memo_case
    with pytest.raises(ValueError, match="Question audit differs"):
        project_sec_evidence(inputs, (second, first, empty))


def _changed_audits(completed, change):
    first, second, empty = completed
    if change == "empty":
        result = empty.result.model_copy(update={"missing_information": ("Other",)})
        return first, second, replace(empty, result=result)
    if change == "result":
        result = first.result.model_copy(update={"answer": "A different answer."})
        return replace(first, result=result), second, empty
    if change == "proposal":
        outcome = EmptyEvidenceCompletion(started_at=SAVED_AT, completed_at=SAVED_AT)
        execution = replace(first.execution, outcome=outcome)
        return replace(first, execution=execution), second, empty
    proposal = first.execution.model_call.proposal
    finding = proposal.findings[0].model_copy(update={"passage_refs": ["P2"]})
    proposal = proposal.model_copy(
        update={"findings": [finding, *proposal.findings[1:]]}
    )
    execution = _with_call(first.execution, proposal=proposal)
    return replace(first, execution=execution), second, empty


@pytest.mark.parametrize(
    "change,message",
    [
        ("empty", "Empty evidence judgment differs from the saved assessment"),
        ("proposal", "Saved question execution lacks its accepted span selection"),
        ("result", "Saved memo assessment differs from the validated result"),
        ("links", "Local group differs from the published citation links"),
    ],
)
def test_projection_rejects_audits_that_differ_from_the_saved_assessment(
    memo_case, change, message
):
    inputs, completed = memo_case
    with pytest.raises(ValueError, match=message):
        project_sec_evidence(inputs, _changed_audits(completed, change))


@pytest.mark.parametrize("mapping", [None, {"P1": ("foreign",)}])
def test_projection_requires_the_saved_group_to_uuid_mapping(memo_case, mapping):
    """Missing or altered group provenance prevents using an otherwise valid span."""
    inputs, (first, *others) = memo_case
    broken = replace(
        first, execution=_with_call(first.execution, passage_ref_mapping=mapping)
    )
    with pytest.raises(ValueError, match="saved passage group"):
        project_sec_evidence(inputs, (broken, *others))


def test_projection_rejects_duplicate_published_ranges(memo_case):
    """Two UUIDs claiming the same range make the local label ambiguous."""
    inputs, (first, *others) = memo_case
    row, unit, footnote = first.result.passages
    duplicate = row.model_copy(update={"passage_id": unit.passage_id})
    result = first.result.model_copy(update={"passages": (row, duplicate, footnote)})
    inputs = inputs.model_copy(
        update={"passages": (row, duplicate, footnote, *inputs.passages[3:])}
    )
    with pytest.raises(ValueError, match="Ambiguous saved passage range"):
        project_sec_evidence(inputs, (replace(first, result=result), *others))


def test_projection_rejects_a_changed_saved_excerpt(memo_case):
    """A changed snapshot fails even if the UUID and offsets still exist."""
    inputs, completed = memo_case
    original, *others = inputs.passages
    altered = original.model_copy(update={"exact_excerpt": "iPhone sales were $99."})
    inputs = inputs.model_copy(update={"passages": (altered, *others)})
    with pytest.raises(ValueError, match="Published Cited Passages differ"):
        project_sec_evidence(inputs, completed)


@pytest.mark.asyncio
async def test_owned_reader_requires_the_batch_pinned_by_the_memo(memo_case):
    """A saved question configuration mismatch aborts the owned reader."""
    inputs, completed = memo_case
    repository = create_autospec(QuestionAssessmentRepository, instance=True)
    batch = SimpleNamespace(
        context=inputs.context,
        configuration_digest=inputs.configuration_digest,
        question_set=SimpleNamespace(content_digest=inputs.question_set_digest),
    )
    repository.get_complete_assessments.return_value = (batch, completed)

    projected = await load_sec_projection(inputs, repository)
    assert len(projected.assessments) == 3
    assert repository.get_complete_assessments.await_args.args == (
        inputs.context.research_job_id,
        inputs.context.owner_user_id,
        inputs.context.assessment_batch_id,
    )

    batch.configuration_digest = "e" * 64
    with pytest.raises(ValueError, match="batch differs"):
        await load_sec_projection(inputs, repository)


@pytest.mark.parametrize("unknown_label", [False, True], ids=["valid", "unknown"])
async def test_writer_receives_scoped_excerpts_and_publishes_only_resolved_labels(
    memo_case, financial_set, unknown_label
):
    """Resolve the same local span ID in two question scopes before publication."""
    assessments, audits = memo_case
    inputs = assemble_financial_memo_input(
        assessments, financial_set, financial_analysis_set_id=financial_set.id
    )
    view = project_sec_evidence(assessments, audits)
    configuration = initial_financial_configuration()

    def respond(messages, info):
        """Copy the labels from the actual writer input into a structured answer."""
        prompt = messages[0].parts[0].content.split("\n", 1)[1]
        first, second, empty = json.loads(prompt)["assessment_input"]["assessments"]
        assert empty["span_excerpts"] == {}
        assert (
            first["span_excerpts"]["E1-S2"]
            == second["span_excerpts"]["E1-S2"]
            == "iPhone sales were $42."
        )
        labels = [q["findings"][0]["citation_labels"][0] for q in (first, second)]
        if unknown_label:
            labels[1] = "Q42.E1-S2"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": " ".join(
                            f"[[passage:{label}]]" for label in labels
                        ),
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    invocation = run_memo_writer(
        inputs=inputs,
        configuration=configuration,
        load_sec_excerpts=preloaded_sec_excerpts(view),
        model=FunctionModel(respond),
    )
    if unknown_label:
        with pytest.raises(MemoExecutionError) as error:
            await invocation
        assert error.value.failure.failure_type == "invalid_output"
    else:
        result = await invocation
        first_id, second_id = [
            a.findings[0].passage_ids[0] for a in assessments.assessments[:2]
        ]
        assert first_id != second_id
        assert (
            result.output.research_memo
            == f"[[passage:{first_id}]] [[passage:{second_id}]]"
        )


async def test_slow_sec_excerpt_read_times_out_before_model_dispatch(
    memo_case, financial_set
):
    assessments, _ = memo_case
    inputs = assemble_financial_memo_input(
        assessments, financial_set, financial_analysis_set_id=financial_set.id
    )
    policy = initial_financial_configuration().model_dump(exclude={"content_digest"})
    policy["execution_limits"]["timeout_seconds"] = 0.05
    configuration = MemoConfiguration.model_validate(policy)
    session_requests = 0

    @asynccontextmanager
    async def blocked_session():
        """Simulate a database session that never opens until cancelled."""
        nonlocal session_requests
        session_requests += 1
        await asyncio.Event().wait()
        yield

    async with asyncio.timeout(3):
        with pytest.raises(MemoExecutionError) as exc:
            await write_memo(
                inputs=inputs,
                configuration=configuration,
                load_sec_excerpts=session_sec_excerpts(blocked_session),
            )

    assert exc.value.failure.failure_type == "timeout"
    assert exc.value.model_usage == {"requests": 0}
    assert session_requests == 1
