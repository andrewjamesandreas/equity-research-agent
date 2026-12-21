"""Owned deterministic assessments persist with pinned configuration and inputs."""

import pytest
from uuid import uuid4

from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from claim_helpers import completion_token
from database.research_jobs.models import ResearchJob
from database.question_assessment.models import (
    QuestionAssessment,
    QuestionAssessmentBatch,
    QuestionExecution,
)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_batch_pins_exact_packet_question_set_and_configuration(
    published_input, assessment_repository, assessment_configuration
):
    inputs, job, packet, *_ = published_input
    repository = assessment_repository
    with pytest.raises(ValueError, match="configuration or a factory, not both"):
        await repository.ensure_batch(
            job.id,
            job.user_id,
            packet.id,
            configuration=assessment_configuration,
            configuration_factory=lambda: assessment_configuration,
        )
    with pytest.raises(
        ValueError, match="New assessment batch requires a configuration"
    ):
        await repository.ensure_batch(job.id, job.user_id, packet.id)
    batch = await repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    recovered = await repository.ensure_batch(job.id, job.user_id, packet.id)
    assert recovered == batch

    def factory_after_pin() -> AssessmentConfiguration:
        raise AssertionError("The factory runs only when no batch exists")

    assert (
        await repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration_factory=factory_after_pin
        )
        == batch
    )
    assert batch.question_set == packet.question_set
    assert batch.configuration == assessment_configuration
    assert batch.configuration_digest == assessment_configuration.content_digest
    assert batch.context.research_job_id == job.id
    assert batch.context.owner_user_id == job.user_id
    assert batch.context.packet_id == packet.id
    assert batch.context.assessment_batch_id == batch.id


async def test_new_batch_requires_provider_capacity_policy_identity(
    published_input, assessment_repository, assessment_configuration
):
    _, job, packet, *_ = published_input
    snapshot = assessment_configuration.model_dump(exclude={"content_digest"})
    snapshot.pop("provider_capacity_policy_id")
    unpinned = AssessmentConfiguration.model_validate(snapshot)
    with pytest.raises(ValueError, match="provider capacity policy"):
        await assessment_repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=unpinned
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_new_batch_requires_explicit_batch_request_and_token_budgets(
    published_input, assessment_repository, assessment_configuration
):
    _, job, packet, *_ = published_input
    payload = assessment_configuration.model_dump(
        mode="json", exclude={"content_digest"}
    )
    for name in (
        "max_batch_requests",
        "max_batch_input_tokens",
        "max_batch_output_tokens",
    ):
        payload["execution_limits"].pop(name)
    # Missing budgets are reported before a missing capacity policy.
    payload.pop("provider_capacity_policy_id")
    unbudgeted = AssessmentConfiguration.model_validate(payload)

    with pytest.raises(ValueError, match="explicitly pinned"):
        await assessment_repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=unbudgeted
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_empty_question_is_durably_completed_without_model_activity(
    published_input, assessment_repository, assessment_configuration
):
    inputs, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    question_input = await inputs.get_for_research_job(job.id, job.user_id, "revenue")
    completed = await assessment_repository.complete_empty_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
    )
    recovered = await assessment_repository.get_assessment(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert recovered == completed
    assert completed.result.status == "insufficient_evidence"
    assert completed.result.answer is None
    assert completed.result.findings == ()
    assert completed.result.passages == ()
    assert completed.result.assessment_rationale == (
        "No selected SEC filing evidence was supplied for this question; "
        "the fixed retrieval queries are search context and cannot support an answer."
    )
    assert completed.result.missing_information == (
        "No selected evidence addresses: Where does revenue come from? "
        "Answer guidance: Describe the reporting period.",
    )
    execution = completed.execution
    assert execution.status == "completed"
    assert execution.origin == "deterministic_empty_evidence"
    assert execution.input == question_input
    assert execution.context.assessment_batch_id == batch.id
    assert execution.context.question_execution_id == execution.id
    assert execution.context.attempt_id == execution.attempt_id
    assert execution.outcome.started_at <= execution.outcome.completed_at
    assert execution.model_call is None


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "field, value",
    [
        ("prompt", "Changed prompt"),
        ("instructions", "Changed instructions"),
        ("model_alias", "new-model"),
        ("provider_route", "other-provider"),
        ("resolved_model_identity", "provider/model-version"),
        ("model_settings", {"temperature": 0.5}),
        ("schema_version", "v2"),
        ("validator_version", "v2"),
        (
            "execution_limits",
            {
                "max_requests": 3,
                "max_input_tokens": 8000,
                "max_output_tokens": 2000,
                "output_retries": 1,
                "timeout_seconds": 60,
                "max_concurrency": 5,
            },
        ),
    ],
)
async def test_recovery_rejects_changed_configuration_without_replacing_pin(
    published_input, assessment_repository, assessment_configuration, field, value
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    payload = assessment_configuration.model_dump(
        mode="json", exclude={"content_digest"}
    )
    payload[field] = value
    changed = AssessmentConfiguration.model_validate(payload)
    assert changed.content_digest != batch.configuration_digest
    with pytest.raises(ValueError, match="already pinned"):
        await assessment_repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=changed
        )
    pinned = await assessment_repository.ensure_batch(job.id, job.user_id, packet.id)
    assert pinned == batch


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_matching_completion_reuses_identities_after_transaction_and_session_recovery(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    first = await assessment_repository.complete_empty_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        recovered_batch = await repository.ensure_batch(job.id, job.user_id, packet.id)
        recovered = await repository.complete_empty_question(
            job.id,
            job.user_id,
            recovered_batch.id,
            "revenue",
            claim_token=await completion_token(
                repository, job.id, job.user_id, recovered_batch.id, "revenue"
            ),
            expected_input_digest=first.execution.input.content_digest,
        )
        assert recovered == first
        with pytest.raises(ValueError, match="digest conflicts"):
            await repository.complete_empty_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=test_token,
                expected_input_digest="f" * 64,
            )
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            == first
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_all_assessment_interfaces_enforce_job_ownership(
    published_input, assessment_repository, assessment_configuration
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    outsider = uuid4()
    with pytest.raises(PermissionError):
        await assessment_repository.ensure_batch(
            job.id, outsider, packet.id, configuration=assessment_configuration
        )
    with pytest.raises(PermissionError):
        await assessment_repository.complete_empty_question(
            job.id,
            outsider,
            batch.id,
            "revenue",
            claim_token=test_token,
        )
    with pytest.raises(PermissionError):
        await assessment_repository.get_assessment(
            job.id, outsider, batch.id, "revenue"
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_batch_and_packet_from_other_job_cannot_be_used(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    other_research_job_id,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    other_job = await get_session.get(ResearchJob, other_research_job_id)
    with pytest.raises(ValueError):
        await assessment_repository.ensure_batch(
            other_job.id,
            other_job.user_id,
            packet.id,
            configuration=assessment_configuration,
        )
    with pytest.raises(ValueError, match="does not belong"):
        await assessment_repository.complete_empty_question(
            other_job.id,
            other_job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
        )
    with pytest.raises(ValueError, match="does not belong"):
        await assessment_repository.get_assessment(
            other_job.id, other_job.user_id, batch.id, "revenue"
        )
    # The database independently forbids attaching the packet to a different job.
    with pytest.raises(IntegrityError):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(QuestionAssessmentBatch).values(
                    id=uuid4(),
                    research_job_id=other_job.id,
                    packet_id=packet.id,
                    question_set_digest=batch.question_set.content_digest,
                    question_set_snapshot=batch.question_set.model_dump(mode="json"),
                    configuration_digest=batch.configuration_digest,
                    configuration_snapshot=batch.configuration.model_dump(mode="json"),
                    run_context=batch.context.model_dump(mode="json"),
                )
            )


async def test_nonempty_selected_evidence_cannot_use_deterministic_completion(
    published_input, assessment_repository, assessment_configuration
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    with pytest.raises(ValueError, match="requires empty"):
        await assessment_repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
        )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_terminal_jobs_cannot_be_backfilled_or_revived(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    status,
):
    _, job, packet, *_ = published_input
    job.status = status
    await get_session.flush()
    with pytest.raises(ValueError, match="Terminal"):
        await assessment_repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=assessment_configuration
        )
    assert (
        await get_session.scalar(
            select(QuestionAssessmentBatch).where(
                QuestionAssessmentBatch.research_job_id == job.id
            )
        )
        is None
    )
    assert job.status == status


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_terminal_jobs_keep_auditable_results_but_reject_more_completion(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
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
    job.status = "completed"
    await get_session.flush()
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )
    with pytest.raises(ValueError, match="Terminal"):
        await assessment_repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
        )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_failed_output_insert_rolls_back_successful_execution(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    await get_session.execute(
        text(
            """CREATE FUNCTION fail_test_assessment_insert() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'test output write failure' USING ERRCODE = '23514'; END; $$"""
        )
    )
    await get_session.execute(
        text(
            """CREATE TRIGGER fail_test_assessment_insert BEFORE INSERT ON gold_question_assessments FOR EACH ROW EXECUTE FUNCTION fail_test_assessment_insert()"""
        )
    )
    with pytest.raises(IntegrityError, match="test output write failure"):
        await assessment_repository.complete_empty_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=test_token,
        )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )
    await get_session.execute(
        text("DROP TRIGGER fail_test_assessment_insert ON gold_question_assessments")
    )
    await get_session.execute(text("DROP FUNCTION fail_test_assessment_insert()"))
    completed = await assessment_repository.complete_empty_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=await completion_token(
            assessment_repository, job.id, job.user_id, batch.id, "revenue"
        ),
    )
    assert completed.execution.status == "completed"


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_caller_transaction_rollback_removes_both_completion_records(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    test_token = await completion_token(
        assessment_repository, job.id, job.user_id, batch.id, "revenue"
    )
    with pytest.raises(RuntimeError, match="caller rollback"):
        async with get_session.begin_nested():
            await assessment_repository.complete_empty_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=test_token,
            )
            raise RuntimeError("caller rollback")
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )
    pinned = await assessment_repository.ensure_batch(job.id, job.user_id, packet.id)
    assert pinned == batch


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_database_forbids_duplicate_batches_and_completed_questions(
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
    duplicate_batch_id = uuid4()
    with pytest.raises(IntegrityError, match="uq_assessment_batch_job_packet"):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(QuestionAssessmentBatch).values(
                    id=duplicate_batch_id,
                    research_job_id=job.id,
                    packet_id=packet.id,
                    question_set_digest=batch.question_set.content_digest,
                    question_set_snapshot=batch.question_set.model_dump(mode="json"),
                    configuration_digest=batch.configuration_digest,
                    configuration_snapshot=batch.configuration.model_dump(mode="json"),
                    run_context=batch.context.model_copy(
                        update={"assessment_batch_id": duplicate_batch_id}
                    ).model_dump(mode="json"),
                )
            )
    with pytest.raises(IntegrityError):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(QuestionAssessment).values(
                    id=uuid4(),
                    batch_id=batch.id,
                    question_id="revenue",
                    execution_id=completed.execution.id,
                    status=completed.result.status,
                    output_snapshot=completed.result.model_dump(mode="json"),
                )
            )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_database_prevents_replacing_pins_results_or_completed_execution(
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
    for statement in (
        update(QuestionAssessmentBatch)
        .where(QuestionAssessmentBatch.id == batch.id)
        .values(configuration_digest="f" * 64),
        update(QuestionExecution)
        .where(QuestionExecution.id == completed.execution.id)
        .values(status="failed"),
        update(QuestionAssessment)
        .where(QuestionAssessment.id == completed.id)
        .values(status="answered"),
    ):
        with pytest.raises(IntegrityError, match="immutable"):
            async with get_session.begin_nested():
                await get_session.execute(statement)
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_completed_assessment_cannot_reference_an_unfinished_execution(
    published_input, assessment_repository, assessment_configuration, get_session
):
    inputs, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    question_input = await inputs.get_for_research_job(job.id, job.user_id, "revenue")
    execution_id = uuid4()
    await get_session.execute(
        insert(QuestionExecution).values(
            id=execution_id,
            attempt_id=uuid4(),
            batch_id=batch.id,
            question_id="revenue",
            status="pending",
            origin="deterministic_empty_evidence",
            input_digest=question_input.content_digest,
            input_snapshot=question_input.model_dump(mode="json"),
            run_context=batch.context.model_dump(mode="json"),
        )
    )
    with pytest.raises(IntegrityError, match="fk_question_assessment_execution"):
        async with get_session.begin_nested():
            await get_session.execute(
                insert(QuestionAssessment).values(
                    id=uuid4(),
                    batch_id=batch.id,
                    question_id="revenue",
                    execution_id=execution_id,
                    status="insufficient_evidence",
                    output_snapshot={"status": "insufficient_evidence"},
                )
            )
