"""Concurrent requests share the durable budgets pinned to their batch."""

import asyncio
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment import agent as agent_module
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.agent import (
    question_agent,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchBudgetExceeded,
    QuestionExecutionCancelled,
    QuestionExecutionError,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.question_assessment.models import QuestionBatchBudgetReservation

from claim_helpers import recorded_failure, session_question_runner

pytestmark = pytest.mark.usefixtures("question_provider_redis")


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
async def test_simultaneous_questions_cannot_reserve_the_same_batch_request(
    published_input, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    await get_session.commit()
    configuration_data = assessment_configuration.model_dump(
        mode="json", exclude={"content_digest"}
    )
    configuration_data["execution_limits"]["max_batch_requests"] = 1
    configuration = AssessmentConfiguration.model_validate(configuration_data)
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        batch = await repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=configuration
        )
        risk_claim = await repository.claim_question(
            job.id, job.user_id, batch.id, "risk"
        )
        outlook_claim = await repository.claim_question(
            job.id, job.user_id, batch.id, "outlook"
        )
        assert risk_claim is not None
        assert outlook_claim is not None
        await session.commit()

    barrier = asyncio.Barrier(2)

    async def reserve(claim, question_id):
        async with sessions() as session:
            await barrier.wait()
            repository = QuestionAssessmentRepository(session, sessions)
            try:
                reservation = await repository.reserve_batch_request(
                    job.id,
                    job.user_id,
                    batch.id,
                    question_id,
                    claim_token=claim.token,
                    reservation_id=uuid4(),
                    input_tokens=20,
                    output_tokens=50,
                )
                await session.commit()
                return reservation
            except QuestionBatchBudgetExceeded as exc:
                await session.rollback()
                return exc

    results = await asyncio.gather(
        reserve(risk_claim, "risk"), reserve(outlook_claim, "outlook")
    )
    assert (
        sum(not isinstance(result, QuestionBatchBudgetExceeded) for result in results)
        == 1
    )
    assert (
        sum(isinstance(result, QuestionBatchBudgetExceeded) for result in results) == 1
    )

    async with sessions() as session:
        count = await session.scalar(
            select(func.count(QuestionBatchBudgetReservation.id)).where(
                QuestionBatchBudgetReservation.batch_id == batch.id
            )
        )
    assert count == 1


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
@pytest.mark.parametrize(
    "interruption,usage,next_input_tokens,exhausted_dimension",
    [
        ("cancelled", RequestUsage(input_tokens=9000, output_tokens=20), 2000, "input"),
        ("timeout", RequestUsage(input_tokens=9000), 2000, "input"),
    ],
    ids=["cancelled-known-usage", "timeout-unknown-output"],
)
async def test_interrupted_reconciliation_retains_usage_before_question_reclaim(
    published_input,
    assessment_configuration,
    get_session,
    monkeypatch,
    phase_timeout,
    interruption,
    usage,
    next_input_tokens,
    exhausted_dimension,
):
    _, job, packet, *_ = published_input
    await get_session.commit()
    configuration_data = assessment_configuration.model_dump(
        mode="json", exclude={"content_digest"}
    )
    configuration_data["execution_limits"].update(
        max_input_tokens=20_000,
        max_output_tokens=4000,
        max_batch_input_tokens=10_000,
        max_batch_output_tokens=2000,
        timeout_seconds=0.5 if interruption == "timeout" else 30,
    )
    configuration = AssessmentConfiguration.model_validate(configuration_data)
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        batch = await repository.ensure_batch(
            job.id, job.user_id, packet.id, configuration=configuration
        )
        await session.commit()

    timeout_scope = phase_timeout(
        agent_module, seconds=configuration.execution_limits.timeout_seconds
    )
    entered_reconciliation = asyncio.Event()
    interrupted_reconciliation = asyncio.Event()
    reconcile = QuestionAssessmentRepository.reconcile_batch_request

    async def pause_before_commit(repository, *args, **kwargs):
        # Cold token counting and real SQL must finish before we trigger expiry.
        assert timeout_scope.when() is None
        await reconcile(repository, *args, **kwargs)
        entered_reconciliation.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted_reconciliation.set()
            raise

    monkeypatch.setattr(
        QuestionAssessmentRepository, "reconcile_batch_request", pause_before_commit
    )

    def respond(messages, info):
        return ModelResponse(parts=[TextPart("Provider response")], usage=usage)

    runner = session_question_runner(sessions)
    with question_agent.override(model=FunctionModel(respond)):
        task = asyncio.create_task(runner.run(job.id, job.user_id, batch.id, "revenue"))
        try:
            # Cold tokenizer and agent setup are not under test; only the phase order is.
            await asyncio.wait_for(entered_reconciliation.wait(), 60)
            if interruption == "cancelled":
                task.cancel()
            else:
                timeout_scope.reschedule(asyncio.get_running_loop().time())
            expected_error = (
                QuestionExecutionCancelled
                if interruption == "cancelled"
                else QuestionExecutionError
            )
            with pytest.raises(expected_error) as error:
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    assert interrupted_reconciliation.is_set()
    assert timeout_scope.expired() == (interruption == "timeout")
    assert error.value.failure.failure_type == interruption
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        recorded = await recorded_failure(session, batch.id, "revenue")
        assert recorded == error.value.failure
        response_attempt = recorded.attempts[0]
        assert response_attempt.outcome == "response"
        reservation = await session.get(
            QuestionBatchBudgetReservation, response_attempt.attempt_id
        )
        assert reservation is not None
        assert reservation.reconciled_at is not None
        assert reservation.actual_input_tokens == (usage.input_tokens or None)
        assert reservation.actual_output_tokens == (usage.output_tokens or None)
        if usage.input_tokens:
            assert reservation.reserved_input_tokens < usage.input_tokens
        if not usage.output_tokens:
            assert reservation.reserved_output_tokens == 2000

        claim = await repository.claim_question(
            job.id, job.user_id, batch.id, "revenue"
        )
        assert claim is not None
        assert claim.attempt_id != reservation.question_execution_attempt_id
        await session.commit()

    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        with pytest.raises(
            QuestionBatchBudgetExceeded, match=f"{exhausted_dimension}-token budget"
        ):
            await repository.reserve_batch_request(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=claim.token,
                reservation_id=uuid4(),
                input_tokens=next_input_tokens,
                output_tokens=1,
            )
