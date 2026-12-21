"""Stored question executions are validated in memory before they are detached."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.services.research_jobs.question_assessment.contracts import (
    ProposedSpanQuestionAssessment,
)
from app.services.research_jobs.question_assessment.execution_records import (
    AssessmentOrigin,
    FailedExecution,
    ModelCompletion,
    QuestionExecutionFailure,
    QuestionExecutionStatus,
    QuestionModelAttempt,
    SuccessfulQuestionExecution,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
)
from assessment_publication_fixtures import fixture_proposal
from database.crud.question_assessment.question_assessments import (
    PinnedAssessmentBatch,
    QuestionAssessmentRepository,
)
from database.question_assessment.models import QuestionExecution

STARTED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
COMPLETED_AT = STARTED_AT + timedelta(seconds=2)
ATTEMPT = QuestionModelAttempt(
    attempt_id=uuid4(),
    model_request_number=1,
    request_number=1,
    provider_retry_number=0,
    outcome="response",
    started_at=STARTED_AT,
    completed_at=COMPLETED_AT,
    provider_latency_ms=12.5,
)
FAILURE = QuestionExecutionFailure(
    failure_type="timeout",
    error_type="TimeoutError",
    message="Question execution timed out",
    started_at=STARTED_AT,
    completed_at=COMPLETED_AT,
    provider_retry_count=0,
    output_retry_count=0,
    provider_latency_ms=0,
    model_usage={"input_tokens": 10},
    attempts=(),
)
PROPOSAL = ProposedSpanQuestionAssessment.model_validate(
    {
        **fixture_proposal("revenue"),
        "passages": [
            {"passage_ref": "growth", "evidence_ref": "E1", "span_ids": ["E1-S1"]}
        ],
    }
)


@pytest.fixture
def batch(sec_retrieval_configuration, assessment_configuration):
    batch_id = uuid4()
    return PinnedAssessmentBatch(
        id=batch_id,
        context=ResearchJobContext(
            research_job_id=uuid4(),
            owner_user_id=uuid4(),
            ticker="AAPL",
            packet_id=uuid4(),
            assessment_batch_id=batch_id,
        ),
        question_set=sec_retrieval_configuration.execution_settings.question_set,
        configuration=assessment_configuration,
        configuration_digest=assessment_configuration.content_digest,
    )


@pytest.fixture
def completed_row(batch, sec_retrieval_configuration):
    """A valid deterministic completion with empty evidence."""
    settings = sec_retrieval_configuration.execution_settings
    question_input = QuestionAssessmentInput(
        context=batch.context.model_copy(update={"assessment_batch_id": None}),
        question=settings.question_set.questions[0],
        question_set_id=settings.question_set.set_id,
        question_set_version=settings.question_set.version,
        question_set_digest=settings.question_set.content_digest,
        processing_job_id=uuid4(),
        configuration_record_id=uuid4(),
        configuration_execution_digest=sec_retrieval_configuration.execution_digest,
        retrieval_scope_id=None,
        permitted_document_ids=(1,),
        chunking_policy=settings.chunking_policy,
        selection_k=10,
        evidence=(),
    )
    execution_id, attempt_id = uuid4(), uuid4()
    return QuestionExecution(
        id=execution_id,
        batch_id=batch.id,
        question_id=question_input.question.question_id,
        attempt_id=attempt_id,
        status=QuestionExecutionStatus.COMPLETED,
        origin=AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE,
        input_digest=question_input.content_digest,
        input_snapshot=question_input.model_dump(mode="json"),
        run_context=batch.context.model_copy(
            update={"question_execution_id": execution_id, "attempt_id": attempt_id}
        ).model_dump(mode="json"),
        started_at=STARTED_AT,
        completed_at=COMPLETED_AT,
        attempts_snapshot=[],
    )


@pytest.fixture
def failed_row(completed_row):
    """A valid failure whose row audit matches its durable diagnostics."""
    completed_row.status = QuestionExecutionStatus.FAILED
    completed_row.origin = AssessmentOrigin.MODEL
    completed_row.model_usage = {"input_tokens": 10}
    completed_row.failure_snapshot = FAILURE.model_dump(mode="json")
    return completed_row


def _execution(row, batch):
    return QuestionAssessmentRepository(None, None)._execution(row, batch)


def test_failed_execution_without_row_latency_takes_audit_from_its_diagnostics(
    failed_row, batch
):
    record = _execution(failed_row, batch)

    assert record.status == QuestionExecutionStatus.FAILED
    assert record.origin == AssessmentOrigin.MODEL
    assert record.outcome == FailedExecution.model_validate(
        {"failure": failed_row.failure_snapshot}
    )
    assert record.outcome.failure.model_usage == {"input_tokens": 10}


def test_model_completion_record_carries_its_successful_audit(completed_row, batch):
    audit = SuccessfulQuestionExecution(
        configuration_digest=batch.configuration_digest,
        proposal=PROPOSAL,
        prepared_citation={"model_visible_digest": "0" * 64},
        passage_ref_mapping={"growth": (str(uuid4()),)},
        model_messages=({"kind": "response", "content": "Assessment"},),
        model_usage={"input_tokens": 100, "output_tokens": 20},
        provider_attempts=(ATTEMPT,),
        provider_latency_ms=12.5,
        started_at=STARTED_AT,
        completed_at=COMPLETED_AT,
    )
    completed_row.origin = AssessmentOrigin.MODEL
    completed_row.proposal_snapshot = audit.proposal.model_dump(mode="json")
    completed_row.prepared_citation_snapshot = audit.prepared_citation
    completed_row.passage_ref_mapping = {
        ref: list(ids) for ref, ids in audit.passage_ref_mapping.items()
    }
    completed_row.model_messages = list(audit.model_messages)
    completed_row.model_usage = audit.model_usage
    completed_row.provider_latency_ms = audit.provider_latency_ms
    completed_row.attempts_snapshot = [ATTEMPT.model_dump(mode="json")]

    record = _execution(completed_row, batch)

    assert record.origin == AssessmentOrigin.MODEL
    assert record.outcome == ModelCompletion(call=audit)


@pytest.mark.parametrize("field", ["started_at", "completed_at"])
def test_execution_with_a_missing_timestamp_is_rejected(completed_row, batch, field):
    setattr(completed_row, field, None)

    with pytest.raises(ValidationError) as error:
        _execution(completed_row, batch)

    assert [item["loc"] for item in error.value.errors()] == [(field,)]


def test_execution_completed_before_it_started_is_rejected(completed_row, batch):
    completed_row.completed_at = STARTED_AT - timedelta(seconds=1)

    with pytest.raises(
        ValueError, match="Empty-evidence completion precedes its start"
    ):
        _execution(completed_row, batch)


def test_failed_execution_without_diagnostics_is_rejected(completed_row, batch):
    completed_row.status = QuestionExecutionStatus.FAILED

    with pytest.raises(ValidationError) as error:
        _execution(completed_row, batch)

    assert [item["loc"] for item in error.value.errors()] == [("failure",)]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model_messages", [{"kind": "response", "content": "Assessment"}]),
        ("proposal_snapshot", PROPOSAL.model_dump(mode="json")),
        ("prepared_citation_snapshot", {"model_visible_digest": "0" * 64}),
        ("passage_ref_mapping", {"growth": [str(uuid4())]}),
    ],
)
def test_failed_execution_with_a_success_transcript_is_rejected(
    failed_row, batch, field, value
):
    setattr(failed_row, field, value)

    with pytest.raises(ValueError, match="differs from its outcome"):
        _execution(failed_row, batch)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model_usage", {"input_tokens": 11}),
        ("provider_latency_ms", 5.0),
        ("completed_at", COMPLETED_AT + timedelta(seconds=1)),
        ("attempts_snapshot", [ATTEMPT.model_dump(mode="json")]),
    ],
)
def test_failed_execution_whose_diagnostics_differ_from_its_audit_is_rejected(
    failed_row, batch, field, value
):
    setattr(failed_row, field, value)

    with pytest.raises(ValueError, match="differs from its outcome"):
        _execution(failed_row, batch)


@pytest.mark.parametrize(
    ("status", "failure_snapshot", "message"),
    [
        (QuestionExecutionStatus.RUNNING, None, "is unfinished"),
        (
            QuestionExecutionStatus.COMPLETED,
            FAILURE.model_dump(mode="json"),
            "differs from its outcome",
        ),
    ],
)
def test_unfinished_or_failure_carrying_completion_is_rejected(
    completed_row, batch, status, failure_snapshot, message
):
    completed_row.status = status
    completed_row.failure_snapshot = failure_snapshot

    with pytest.raises(ValueError, match=message):
        _execution(completed_row, batch)


@pytest.mark.parametrize(
    ("origin", "field", "value", "message"),
    [
        ("unknown", None, None, "not a valid AssessmentOrigin"),
        (
            AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE,
            "model_usage",
            {},
            "differs from its outcome",
        ),
        (
            AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE,
            "provider_latency_ms",
            1.0,
            "differs from its outcome",
        ),
        (
            AssessmentOrigin.DETERMINISTIC_EMPTY_EVIDENCE,
            "attempts_snapshot",
            [ATTEMPT.model_dump(mode="json")],
            "differs from its outcome",
        ),
    ],
)
def test_deterministic_completion_with_model_audit_or_unknown_origin_is_rejected(
    completed_row, batch, origin, field, value, message
):
    completed_row.origin = origin
    if field is not None:
        setattr(completed_row, field, value)

    with pytest.raises(ValueError, match=message):
        _execution(completed_row, batch)
