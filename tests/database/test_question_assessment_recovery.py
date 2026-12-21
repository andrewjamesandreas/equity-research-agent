"""Batch recovery through the owned durable assessment repository."""

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchBudgetExceeded,
    QuestionExecutionFailure,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from claim_helpers import completion_token
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
)
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionBatchBudgetReservation,
    QuestionCitedPassage,
    QuestionEvidenceFinding,
    QuestionExecution,
    QuestionFindingPassage,
)
from database.documents.models import RegulatoryFilingChunks


from assessment_publication_fixtures import (
    SUPPORTED_VERSIONS,
    complete_cited,
    fixture_proposal,
)


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_executable_recovery_rejects_unsupported_pinned_contract_versions(
    partial_batch, assessment_repository
):
    job, batch, completed = partial_batch
    with pytest.raises(ValueError, match="versions"):
        await assessment_repository.recover_batch(
            job.id,
            job.user_id,
            batch.id,
            supported_versions=frozenset({("empty-evidence/v1", "v2")}),
        )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_batch_reads_verify_the_current_authoritative_job_context(
    partial_batch, assessment_repository, get_session
):
    job, batch, _ = partial_batch
    job.ticker = "MSFT"
    await get_session.flush()
    with pytest.raises(ValueError, match="context"):
        await assessment_repository.ensure_batch(
            job.id, job.user_id, batch.context.packet_id
        )


@pytest.fixture
async def partial_batch(
    published_input, assessment_repository, assessment_configuration
):
    inputs, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    completed = await complete_cited(
        assessment_repository,
        inputs,
        job,
        batch,
        "revenue",
        fixture_proposal("revenue"),
    )
    return job, batch, completed


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_crash_recovery_reuses_completed_output_and_only_returns_unfinished_questions(
    partial_batch, published_input, get_session
):
    job, batch, completed = partial_batch
    inputs, *_ = published_input
    expected = tuple(
        [
            await inputs.get_for_research_job(job.id, job.user_id, question_id)
            for question_id in ("risk", "outlook")
        ]
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        recovered = await repository.recover_batch(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        assert recovered.batch == batch
        assert recovered.completed == (completed,)
        assert recovered.unfinished_inputs == expected
        assert (
            await repository.recover_batch(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )
            == recovered
        )
        risk = await repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "risk",
            claim_token=await completion_token(
                repository, job.id, job.user_id, batch.id, "risk"
            ),
        )
        again = await repository.recover_batch(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        assert again.completed == (completed, risk)
        assert [item.question.question_id for item in again.unfinished_inputs] == [
            "outlook"
        ]


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_batch_budget_recovery_reconciles_known_usage_and_holds_unknown_usage(
    partial_batch, assessment_repository, get_session, published_input
):
    job, batch, _ = partial_batch
    first_claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "risk"
    )
    assert first_claim is not None
    first_reservation_id = uuid4()
    first = await assessment_repository.reserve_batch_request(
        job.id,
        job.user_id,
        batch.id,
        "risk",
        claim_token=first_claim.token,
        reservation_id=first_reservation_id,
        input_tokens=100,
        output_tokens=100,
    )
    assert first.max_output_tokens == 100
    await assessment_repository.reconcile_batch_request(
        job.id,
        job.user_id,
        batch.id,
        "risk",
        claim_token=first_claim.token,
        reservation_id=first_reservation_id,
        input_tokens=None,
        output_tokens=15,
    )
    reconciled = await get_session.get(
        QuestionBatchBudgetReservation, first_reservation_id
    )
    assert reconciled.actual_input_tokens is None
    assert reconciled.reserved_input_tokens == 100
    first_reconciled_at = reconciled.reconciled_at
    reconcile_first = dict(
        claim_token=first_claim.token, reservation_id=first_reservation_id
    )
    assert (
        await assessment_repository.reconcile_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "risk",
            **reconcile_first,
            input_tokens=None,
            output_tokens=15,
        )
        is None
    )
    assert reconciled.reconciled_at == first_reconciled_at
    with pytest.raises(ValueError, match="reconciled with other usage"):
        await assessment_repository.reconcile_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "risk",
            **reconcile_first,
            input_tokens=None,
            output_tokens=16,
        )
    with pytest.raises(ValueError, match="Actual input tokens must be a nonnegative"):
        await assessment_repository.reconcile_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "risk",
            **reconcile_first,
            input_tokens=-1,
            output_tokens=15,
        )

    second_claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "outlook"
    )
    assert second_claim is not None
    # Unknown input usage keeps holding its full reservation.
    with pytest.raises(QuestionBatchBudgetExceeded, match="input-token budget"):
        await assessment_repository.reserve_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "outlook",
            claim_token=second_claim.token,
            reservation_id=uuid4(),
            input_tokens=99_901,
            output_tokens=1,
        )
    second_reservation_id = uuid4()
    second = await assessment_repository.reserve_batch_request(
        job.id,
        job.user_id,
        batch.id,
        "outlook",
        claim_token=second_claim.token,
        reservation_id=second_reservation_id,
        input_tokens=99_900,
        output_tokens=30_000,
    )
    assert second.max_output_tokens == 19_985
    with pytest.raises(ValueError, match="does not belong to the active attempt"):
        await assessment_repository.reconcile_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "outlook",
            claim_token=second_claim.token,
            reservation_id=first_reservation_id,
            input_tokens=None,
            output_tokens=15,
        )
    assert await assessment_repository.reconcile_batch_request(
        job.id,
        job.user_id,
        batch.id,
        "outlook",
        claim_token=second_claim.token,
        reservation_id=second_reservation_id,
        input_tokens=99_900,
        output_tokens=19_986,
    ) == (
        "Provider-reported output usage crossed the pinned assessment batch "
        "output-token budget of 20000."
    )

    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    recovered_repository = QuestionAssessmentRepository(get_session, sessions)
    execution_row = await get_session.get(QuestionExecution, second_claim.execution_id)
    assert execution_row is not None
    execution_row.claim_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await get_session.flush()
    recovered_claim = await recovered_repository.claim_question(
        job.id, job.user_id, batch.id, "outlook"
    )
    assert recovered_claim is not None
    assert recovered_claim.attempt_id != second_claim.attempt_id
    assert (
        recovered_claim.batch.configuration.execution_limits.max_batch_output_tokens
        == 20_000
    )
    with pytest.raises(QuestionBatchBudgetExceeded, match="output-token budget"):
        await recovered_repository.reserve_batch_request(
            job.id,
            job.user_id,
            batch.id,
            "outlook",
            claim_token=recovered_claim.token,
            reservation_id=uuid4(),
            input_tokens=0,
            output_tokens=1,
        )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
@pytest.mark.parametrize("status", ["running", "failed"])
async def test_recovery_returns_unclaimed_historical_work_without_taking_ownership(
    partial_batch, published_input, assessment_repository, get_session, status
):
    job, batch, completed = partial_batch
    inputs, *_ = published_input
    question_input = await inputs.get_for_research_job(job.id, job.user_id, "outlook")
    if status == "failed":
        now = datetime.now(timezone.utc)
        claim = await assessment_repository.claim_question(
            job.id, job.user_id, batch.id, "outlook"
        )
        await assessment_repository.record_failed_question(
            job.id,
            job.user_id,
            batch.id,
            "outlook",
            claim_token=claim.token,
            failure=QuestionExecutionFailure(
                failure_type="provider_failure",
                error_type="ModelHTTPError",
                message="Provider returned HTTP 400; correct the pinned route.",
                started_at=now,
                completed_at=now,
                provider_retry_count=0,
                output_retry_count=0,
                provider_latency_ms=0,
                attempts=(),
            ),
        )
    else:
        await _insert_unfinished_execution(get_session, question_input, batch, status)
    recovered = await assessment_repository.recover_batch(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    assert recovered.completed == (completed,)
    assert [item.question.question_id for item in recovered.unfinished_inputs] == [
        "risk",
        "outlook",
    ]
    assert recovered.blocked_question_ids == ()


async def _insert_unfinished_execution(get_session, question_input, batch, status):
    execution_id, attempt_id = uuid4(), uuid4()
    await get_session.execute(
        insert(QuestionExecution).values(
            id=execution_id,
            attempt_id=attempt_id,
            batch_id=batch.id,
            question_id="outlook",
            status=status,
            origin="model",
            input_digest=question_input.content_digest,
            input_snapshot=question_input.model_dump(mode="json"),
            run_context=batch.context.model_copy(
                update={
                    "question_execution_id": execution_id,
                    "attempt_id": attempt_id,
                }
            ).model_dump(mode="json"),
        )
    )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_batch_recovery_rejects_corrupt_retained_records_before_exposing_work(
    partial_batch,
    published_input,
    assessment_repository,
    get_session,
    subtests,
):
    job, batch, completed = partial_batch
    _, _, _, chunk, document = published_input
    chunk_id, chunk_metadata = chunk.chunk_id, chunk.chunk_metadata
    output = completed.result.model_dump(mode="json")
    saved_input = completed.execution.input

    async def without_guards(*tables):
        # Simulate damaged retained records, bypassing only the test database's guards.
        for table in tables:
            await get_session.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))

    async def missing_output():
        await without_guards("gold_question_assessments")
        await get_session.execute(
            delete(QuestionAssessment).where(QuestionAssessment.id == completed.id)
        )

    async def unknown_question():
        await get_session.execute(
            insert(QuestionExecution).values(
                id=uuid4(),
                attempt_id=uuid4(),
                batch_id=batch.id,
                question_id="unknown",
                status="pending",
                origin="model",
                input_digest=saved_input.content_digest,
                input_snapshot=saved_input.model_dump(mode="json"),
                run_context=completed.execution.context.model_dump(mode="json"),
            )
        )

    async def missing_configuration_digest():
        await without_guards("gold_question_assessment_batches")
        await get_session.execute(
            update(QuestionAssessmentBatch)
            .where(QuestionAssessmentBatch.id == batch.id)
            .values(
                configuration_snapshot=batch.configuration.model_dump(
                    mode="json", exclude={"content_digest"}
                )
            )
        )

    async def chunk_content():
        await get_session.execute(
            update(RegulatoryFilingChunks)
            .where(RegulatoryFilingChunks.chunk_id == chunk_id)
            .values(chunk_content="Revenue grew 30%")
        )

    async def submission_metadata():
        document.submission_metadata = {"report_date": "2023-12-31"}
        await get_session.flush()

    async def corrupt_output(change):
        payload = copy.deepcopy(output)
        change(payload["passages"][0])
        await without_guards("gold_question_assessments")
        await get_session.execute(
            update(QuestionAssessment)
            .where(QuestionAssessment.id == completed.id)
            .values(output_snapshot=payload)
        )

    async def excerpt():
        await corrupt_output(
            lambda passage: passage.update(exact_excerpt="Revenue grew 30%")
        )

    async def citation_range():
        await corrupt_output(lambda passage: passage.update(start_offset=1))

    def corrupt_position(model):
        async def corrupt():
            await without_guards(model.__tablename__)
            await get_session.execute(
                update(model)
                .where(model.assessment_id == completed.id, model.position == 0)
                .values(position=3)
            )

        return corrupt

    async def missing_input_digest():
        await without_guards("gold_question_executions")
        await get_session.execute(
            update(QuestionExecution)
            .where(QuestionExecution.id == completed.execution.id)
            .values(
                input_snapshot=saved_input.model_dump(
                    mode="json", exclude={"content_digest"}
                )
            )
        )

    corruptions = {
        "missing_output": missing_output,
        "unknown_question": unknown_question,
        "missing_configuration_digest": missing_configuration_digest,
        "chunk_content": chunk_content,
        "submission_metadata": submission_metadata,
        "excerpt": excerpt,
        "range": citation_range,
        "passage_position": corrupt_position(QuestionCitedPassage),
        "finding_position": corrupt_position(QuestionEvidenceFinding),
        "support_position": corrupt_position(QuestionFindingPassage),
        "missing_input_digest": missing_input_digest,
    }
    assert chunk_metadata  # Loaded before any savepoint can expire it.
    for name, corrupt in corruptions.items():
        with subtests.test(corruption=name):
            savepoint = await get_session.begin_nested()
            try:
                await corrupt()
                with pytest.raises(ValueError):
                    await assessment_repository.recover_batch(
                        job.id,
                        job.user_id,
                        batch.id,
                        supported_versions=SUPPORTED_VERSIONS,
                    )
            finally:
                await savepoint.rollback()
                get_session.expire_all()
                for row in (job, chunk, document):
                    await get_session.refresh(row)

    # Each corruption was isolated: the retained records still recover cleanly.
    recovered = await assessment_repository.recover_batch(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    assert recovered.completed == (completed,)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_deterministic_recovery_verifies_saved_scope_against_authoritative_input(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    completed = await assessment_repository.complete_empty_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
    )
    payload = completed.execution.input.model_dump(
        mode="json", exclude={"content_digest"}
    )
    payload["permitted_document_ids"] = [999999]
    changed = QuestionAssessmentInput.model_validate(payload)
    await get_session.execute(
        text("ALTER TABLE gold_question_executions DISABLE TRIGGER USER")
    )
    await get_session.execute(
        update(QuestionExecution)
        .where(QuestionExecution.id == completed.execution.id)
        .values(
            input_snapshot=changed.model_dump(mode="json"),
            input_digest=changed.content_digest,
        )
    )
    with pytest.raises(ValueError, match="authoritative"):
        await assessment_repository.recover_batch(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_recovery_uses_saved_settings_when_local_yaml_is_missing(
    partial_batch, assessment_repository, monkeypatch
):
    job, batch, completed = partial_batch

    def missing_yaml(path, *args, **kwargs):
        raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "read_text", missing_yaml)
    recovered = await assessment_repository.recover_batch(
        job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
    )
    assert recovered.batch == batch
    assert recovered.completed == (completed,)
    assert [item.question.question_id for item in recovered.unfinished_inputs] == [
        "risk",
        "outlook",
    ]


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
@pytest.mark.parametrize("status", ["running", "failed"])
async def test_recovery_exposes_work_only_for_active_owned_research_jobs(
    partial_batch, assessment_repository, get_session, status
):
    job, batch, completed = partial_batch
    job.status = status
    await get_session.flush()
    with pytest.raises(PermissionError):
        await assessment_repository.recover_batch(
            job.id, uuid4(), batch.id, supported_versions=SUPPORTED_VERSIONS
        )
    with pytest.raises(ValueError, match="does not belong"):
        await assessment_repository.get_assessment(
            job.id, job.user_id, uuid4(), "revenue"
        )
    if status in ("pending", "running"):
        recovered = await assessment_repository.recover_batch(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        assert recovered.completed == (completed,)
        assert len(recovered.unfinished_inputs) == 2
    else:
        with pytest.raises(ValueError, match="Terminal"):
            await assessment_repository.recover_batch(
                job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
            )
        assert (
            await assessment_repository.get_assessment(
                job.id, job.user_id, batch.id, "revenue"
            )
            == completed
        )
    # Audit reads of an unfinished batch stay available without a write lock.
    assert (
        await assessment_repository.get_complete_assessments(
            job.id, job.user_id, batch.id, supported_versions=SUPPORTED_VERSIONS
        )
        is None
    )
    assert job.status == status
