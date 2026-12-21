"""Single-question execution publishes a recoverable, owned assessment."""

import asyncio
from datetime import datetime, timezone

import pytest
from uuid import uuid4
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy import event, select

from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment import agent as agent_module
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchBudgetExceeded,
    QuestionBatchBudgetOverrun,
    QuestionExecutionCancelled,
    QuestionExecutionError,
    QuestionExecutionFailure,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.question_assessment.models import (
    QuestionBatchBudgetReservation,
    QuestionExecution,
)

from claim_helpers import (
    question_attempts,
    recorded_failure,
    session_question_runner,
)

pytestmark = pytest.mark.usefixtures("question_provider_redis")


async def test_runner_publishes_partial_answer_and_successful_call_audit(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    calls = []

    def respond(messages, info):
        calls.append(messages)
        assert info.function_tools == []
        assert info.model_settings == {
            "temperature": 0,
            "max_tokens": 2000,
            "extra_headers": {"x-litellm-num-retries": "0"},
        }
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "status": "partial",
                        "answer": "Revenue grew 20%; the reporting period is unavailable.",
                        "assessment_rationale": "Growth is disclosed without its period.",
                        "missing_information": ["Reporting period"],
                        "limitations": ["Selected evidence only"],
                        "conflicts": [],
                        "findings": [
                            {
                                "finding_ref": "F1",
                                "statement": "Revenue grew 20%.",
                                "passage_refs": ["P1"],
                            }
                        ],
                        "passages": [
                            {
                                "passage_ref": "P1",
                                "evidence_ref": "E1",
                                "span_ids": ["E1-S1", "E1-S2", "E1-S3"],
                            }
                        ],
                    },
                )
            ],
            model_name="resolved-test-model",
            usage=RequestUsage(input_tokens=100, output_tokens=25),
        )

    with question_agent.override(model=FunctionModel(respond)):
        completed = await session_question_runner(sessions).run(
            job.id, job.user_id, batch.id, "revenue"
        )
        # Recovery must use the saved completion without another model call.
        repeated = await session_question_runner(sessions).run(
            job.id, job.user_id, batch.id, "revenue"
        )
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        recovered = await repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        reservations = tuple(
            (
                await session.scalars(
                    select(QuestionBatchBudgetReservation).where(
                        QuestionBatchBudgetReservation.batch_id == batch.id
                    )
                )
            ).all()
        )
    assert recovered == repeated == completed
    assert len(calls) == 1
    assert completed.result.status == "partial"
    assert [item.exact_excerpt for item in completed.result.passages] == [
        "Revenue",
        "grew",
        "20%",
    ]
    assert completed.execution.model_call.model_usage["requests"] == 1
    assert completed.execution.model_call.model_messages
    assert completed.execution.model_call.provider_latency_ms >= 0
    assert (
        completed.execution.model_call.provider_attempts[0].provider_capacity_wait_ms
        >= 0
    )
    assert (
        completed.execution.model_call.provider_attempts[0].provider_retry_number == 0
    )
    assert completed.execution.model_call.model_usage["input_tokens"] == 100
    assert completed.execution.model_call.model_usage["output_tokens"] == 25
    assert completed.execution.context.assessment_batch_id == batch.id
    assert completed.execution.context.question_execution_id == completed.execution.id
    assert len(reservations) == 1
    assert (
        reservations[0].id
        == completed.execution.model_call.provider_attempts[0].attempt_id
    )
    assert reservations[0].reconciled_at is not None
    assert reservations[0].actual_input_tokens is not None
    assert reservations[0].actual_output_tokens is not None


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_runner_keeps_valid_assessment_and_blocks_requests_after_batch_budget_overrun(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    config_data = assessment_configuration.model_dump(exclude={"content_digest"})
    config_data["execution_limits"]["max_input_tokens"] = 200_000
    configuration = type(assessment_configuration).model_validate(config_data)
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    overrun_reason = (
        "Provider-reported input usage crossed the pinned assessment batch "
        "input-token budget of 100000."
    )

    def respond(messages, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "status": "partial",
                        "answer": "Revenue grew 20%; the reporting period is unavailable.",
                        "assessment_rationale": "Growth is disclosed without its period.",
                        "missing_information": ["Reporting period"],
                        "limitations": ["Selected evidence only"],
                        "conflicts": [],
                        "findings": [
                            {
                                "finding_ref": "F1",
                                "statement": "Revenue grew 20%.",
                                "passage_refs": ["P1"],
                            }
                        ],
                        "passages": [
                            {
                                "passage_ref": "P1",
                                "evidence_ref": "E1",
                                "span_ids": ["E1-S1", "E1-S2", "E1-S3"],
                            }
                        ],
                    },
                )
            ],
            usage=RequestUsage(input_tokens=100_001, output_tokens=25),
        )

    with question_agent.override(model=FunctionModel(respond)):
        with pytest.raises(QuestionBatchBudgetOverrun, match="input-token budget"):
            await session_question_runner(sessions).run(
                job.id, job.user_id, batch.id, "revenue"
            )

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        completed = await repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        reservations = tuple(
            (
                await session.scalars(
                    select(QuestionBatchBudgetReservation).where(
                        QuestionBatchBudgetReservation.batch_id == batch.id
                    )
                )
            ).all()
        )

    assert completed is not None
    assert completed.result.status == "partial"
    assert completed.execution.model_call.model_usage["input_tokens"] == 100_001
    assert (
        completed.execution.model_call.provider_attempts[0].batch_budget_overrun_reason
        == overrun_reason
    )
    assert len(reservations) == 1
    assert reservations[0].actual_input_tokens == 100_001
    assert reservations[0].reconciled_at is not None
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        next_claim = await repository.claim_question(
            job.id, job.user_id, batch.id, "outlook"
        )
        assert next_claim is not None
        with pytest.raises(QuestionBatchBudgetExceeded, match="input-token budget"):
            await repository.reserve_batch_request(
                job.id,
                job.user_id,
                batch.id,
                "outlook",
                claim_token=next_claim.token,
                reservation_id=uuid4(),
                input_tokens=0,
                output_tokens=1,
            )


@pytest.mark.parametrize(
    "failure", ["provider", "citation", "schema", "owner", "batch"]
)
async def test_failed_invocations_publish_no_assessment_or_successful_execution(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    failure,
):
    _, job, packet, *_ = published_input
    if failure == "schema":
        config_data = assessment_configuration.model_dump(exclude={"content_digest"})
        config_data["schema_version"] = "unsupported"
        assessment_configuration = type(assessment_configuration).model_validate(
            config_data
        )
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    requests = 0

    def respond(messages, info):
        nonlocal requests
        requests += 1
        if failure in {"owner", "batch", "schema"}:
            pytest.fail("Unverified context must not reach the model")
        if failure == "provider":
            raise RuntimeError("Simulated provider failure")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "status": "answered",
                        "answer": "Revenue grew 30%.",
                        "assessment_rationale": "Reported growth.",
                        "missing_information": [],
                        "limitations": [],
                        "conflicts": [],
                        "findings": [
                            {
                                "finding_ref": "F1",
                                "statement": "Revenue grew 30%.",
                                "passage_refs": ["P1"],
                            }
                        ],
                        "passages": [
                            {
                                "passage_ref": "P1",
                                "evidence_ref": "E1",
                                "span_ids": ["E1-S99"],
                            }
                        ],
                    },
                )
            ]
        )

    runner = session_question_runner(sessions)
    with question_agent.override(model=FunctionModel(respond)):
        if failure in {"provider", "citation", "schema"}:
            with pytest.raises(QuestionExecutionError) as error:
                await runner.run(job.id, job.user_id, batch.id, "revenue")
            expected = {
                "provider": "provider_failure",
                "citation": "malformed_output",
                "schema": "configuration_error",
            }[failure]
            assert error.value.failure.failure_type == expected
            [attempt] = await question_attempts(
                assessment_repository.session, batch.id, "revenue"
            )
            assert (
                QuestionExecutionFailure.model_validate(attempt.failure_snapshot)
                == error.value.failure
            )
            assert requests == len(error.value.failure.attempts)
        else:
            error_type = PermissionError if failure == "owner" else ValueError
            with pytest.raises(error_type):
                await runner.run(
                    job.id,
                    uuid4() if failure == "owner" else job.user_id,
                    uuid4() if failure == "batch" else batch.id,
                    "revenue",
                )
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        recorded = await recorded_failure(session, batch.id, "revenue")
        reservations = tuple(
            (
                await session.scalars(
                    select(QuestionBatchBudgetReservation).where(
                        QuestionBatchBudgetReservation.batch_id == batch.id
                    )
                )
            ).all()
        )
        row = await session.scalar(
            select(QuestionExecution).where(QuestionExecution.batch_id == batch.id)
        )
        if failure in {"provider", "citation", "schema"}:
            assert recorded is not None
            assert recorded.failure_type == expected
            assert bool(recorded.attempts) == (failure != "schema")
            if failure == "schema":
                # A model failure before any request stores NULL latency, not zero.
                assert row.origin == "model"
                assert row.provider_latency_ms is None
                assert row.failure_snapshot["provider_latency_ms"] == 0
            assert len(reservations) == requests
            if failure == "provider":
                assert reservations[0].reconciled_at is None
                assert reservations[0].actual_input_tokens is None
                assert reservations[0].actual_output_tokens is None
        else:
            assert recorded is None


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
@pytest.mark.parametrize("failure", ["timeout", "cancelled", "backoff"])
async def test_runner_persists_interrupted_execution_diagnostics(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    failure,
    monkeypatch,
    phase_timeout,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    entered_provider = asyncio.Event()

    async def wait_in_backoff(seconds):
        entered_provider.set()
        await asyncio.Event().wait()

    if failure == "backoff":
        monkeypatch.setattr(
            "app.services.research_jobs.question_assessment.model_call.async_sleep",
            wait_in_backoff,
        )

    async def respond(messages, info):
        if failure == "backoff":
            raise ModelHTTPError(503, model_name="pinned-question-alias")
        entered_provider.set()
        await asyncio.Event().wait()

    runner = session_question_runner(sessions)
    committed = await runner.run(job.id, job.user_id, batch.id, "risk")
    timeout_scope = phase_timeout(
        agent_module, seconds=assessment_configuration.execution_limits.timeout_seconds
    )
    with question_agent.override(model=FunctionModel(respond)):
        task = asyncio.create_task(runner.run(job.id, job.user_id, batch.id, "revenue"))
        try:
            await asyncio.wait_for(entered_provider.wait(), 10)
            if failure == "timeout":
                timeout_scope.reschedule(asyncio.get_running_loop().time())
                error = QuestionExecutionError
            else:
                task.cancel()
                error = QuestionExecutionCancelled
            with pytest.raises(error):
                await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        recorded = await recorded_failure(session, batch.id, "revenue")
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "risk")
            == committed
        )

    assert recorded is not None
    assert recorded.failure_type == ("timeout" if failure == "timeout" else "cancelled")
    assert len(recorded.attempts) == 1
    assert recorded.attempts[0].outcome == (
        "provider_error" if failure == "backoff" else "interrupted"
    )
    assert recorded.provider_retry_count == 0


@pytest.mark.parametrize(
    ("publication_error", "failure_type"),
    [
        (asyncio.CancelledError, "cancelled"),
        (RuntimeError, "provider_failure"),
    ],
)
async def test_publication_failure_retains_known_usage_without_a_partial_result(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    publication_error,
    failure_type,
):
    _, job, packet, *_ = published_input
    config_data = assessment_configuration.model_dump(exclude={"content_digest"})
    config_data["execution_limits"]["max_requests"] = 3
    config_data["execution_limits"]["max_input_tokens"] = 20_000
    config_data["execution_limits"]["retry_backoff_seconds"] = 0
    configuration = type(assessment_configuration).model_validate(config_data)
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    def interrupt_publication(mapper, connection, target):
        if target.status == "completed":
            raise publication_error("Injected publication failure")

    requests = 0

    def respond(messages, info):
        nonlocal requests
        requests += 1
        if requests == 1:
            raise ModelHTTPError(503, model_name="pinned-question-alias")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "status": "insufficient_evidence",
                        "answer": "Invalid insufficient-evidence answer"
                        if requests == 2
                        else None,
                        "assessment_rationale": "The reporting period is missing.",
                        "missing_information": ["Reporting period"],
                        "limitations": [],
                        "conflicts": [],
                        "findings": [],
                        "passages": [],
                    },
                )
            ],
            usage=RequestUsage(
                input_tokens=100,
                output_tokens=25,
                cache_read_tokens=10,
                cache_write_tokens=5,
            ),
        )

    event.listen(QuestionExecution, "before_update", interrupt_publication)
    try:
        with (
            question_agent.override(model=FunctionModel(respond)),
            pytest.raises(
                QuestionExecutionCancelled
                if failure_type == "cancelled"
                else publication_error
            ) as error,
        ):
            await session_question_runner(sessions).run(
                job.id, job.user_id, batch.id, "revenue"
            )
    finally:
        event.remove(QuestionExecution, "before_update", interrupt_publication)

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        recorded = await recorded_failure(session, batch.id, "revenue")
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        assert (
            await QuestionAssessmentSetRepository(
                session, repository
            ).get_for_research_job(
                job.id,
                job.user_id,
                batch.id,
                supported_versions={
                    (configuration.schema_version, configuration.validator_version)
                },
            )
            is None
        )
    assert requests == 3
    assert recorded.failure_type == failure_type
    assert recorded.error_type == publication_error.__name__
    assert recorded.message == (
        "Question execution was interrupted during result publication."
        if failure_type == "cancelled"
        else "Question worker failed before completing publication."
    )
    if failure_type == "cancelled":
        assert isinstance(error.value.__cause__, publication_error)
    else:
        assert str(error.value) == "Injected publication failure"
    assert [attempt.outcome for attempt in recorded.attempts] == [
        "provider_error",
        "response",
        "response",
    ]
    assert [attempt.request_number for attempt in recorded.attempts] == [
        1,
        2,
        3,
    ]
    assert recorded.provider_retry_count == 1
    assert recorded.output_retry_count == 1
    assert recorded.model_usage["requests"] == 3
    assert recorded.model_usage["input_tokens"] == 200
    assert recorded.model_usage["output_tokens"] == 50
    assert recorded.model_usage["cache_read_tokens"] == 20
    assert recorded.model_usage["cache_write_tokens"] == 10
    assert recorded.provider_capacity_policy.policy_id == "sec-question-provider/v1"
    assert recorded.provider_route == configuration.provider_route
    assert recorded.provider_latency_ms > 0
    assert recorded.provider_capacity_wait_ms > 0
    assert recorded.started_at <= recorded.attempts[0].started_at
    assert recorded.completed_at >= recorded.attempts[-1].completed_at


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_model_free_publication_failure_has_no_provider_diagnostics(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    def fail_publication(mapper, connection, target):
        if target.status == "completed":
            raise RuntimeError("Injected deterministic publication failure")

    def unexpected_model_call(messages, info):
        pytest.fail("Empty evidence must not invoke a model")

    started_at = datetime.now(timezone.utc)
    event.listen(QuestionExecution, "before_update", fail_publication)
    try:
        with (
            question_agent.override(model=FunctionModel(unexpected_model_call)),
            pytest.raises(
                RuntimeError, match="Injected deterministic publication failure"
            ),
        ):
            await session_question_runner(sessions).run(
                job.id, job.user_id, batch.id, "revenue"
            )
    finally:
        event.remove(QuestionExecution, "before_update", fail_publication)

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        failure = await recorded_failure(session, batch.id, "revenue")
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        assert (
            await QuestionAssessmentSetRepository(
                session, repository
            ).get_for_research_job(
                job.id,
                job.user_id,
                batch.id,
                supported_versions={
                    (
                        assessment_configuration.schema_version,
                        assessment_configuration.validator_version,
                    )
                },
            )
            is None
        )
    assert failure.failure_type == "provider_failure"
    assert (
        started_at
        <= failure.started_at
        <= failure.completed_at
        <= datetime.now(timezone.utc)
    )
    assert failure.model_usage is None
    assert failure.attempts == ()
    assert failure.provider_retry_count == failure.output_retry_count == 0
    assert failure.provider_latency_ms == failure.provider_capacity_wait_ms == 0
    assert failure.provider_capacity_policy is None
    assert failure.provider_route == assessment_configuration.provider_route
