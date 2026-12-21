"""Question claims and fencing through owned repository operations."""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.question_assessment.agent import question_agent
from app.services.research_jobs.question_assessment import agent as agent_module
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionError,
    QuestionExecutionFailure,
    QuestionModelAttempt,
    QuestionWorkClaimedError,
    publication_execution_failure,
)
from app.services.research_jobs.question_assessment.store import SessionQuestionRunStore
from database.crud.claims import ClaimLostError
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.question_assessment.models import (
    QuestionExecution,
    QuestionExecutionAttempt,
)
from database.research_jobs.models import ResearchJob

from assessment_publication_fixtures import (
    SUPPORTED_VERSIONS,
    cited_result,
    fixture_proposal,
)
from claim_helpers import question_attempts, session_question_runner

pytestmark = pytest.mark.usefixtures("question_provider_redis")


def _failure(claim, failure_type="provider_failure", error_type="RuntimeError"):
    """Return diagnostics for a claimed attempt that made no provider call."""
    return publication_execution_failure(
        audit=None,
        failure_type=failure_type,
        error_type=error_type,
        message="Question worker reported a failed attempt.",
        completed_at=datetime.now(timezone.utc),
        fallback_started_at=claim.started_at,
        provider_route=claim.batch.configuration.provider_route,
    )


def _retained_attempt_state(attempt: QuestionExecutionAttempt) -> tuple:
    """Return the columns a finished attempt must keep after a later reclaim."""
    return (
        attempt.id,
        attempt.token,
        attempt.status,
        attempt.started_at,
        attempt.expires_at,
        attempt.finished_at,
        attempt.failure_type,
        attempt.attempts_snapshot,
        attempt.failure_snapshot,
    )


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_blocked_failure_recording_gives_up_at_lock_timeout_and_fences_reclaim(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert claim is not None
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    store = SessionQuestionRunStore(
        sessions, failure_lock_timeout_ms=100, failure_statement_timeout_ms=300
    )
    failure = _failure(claim, "cancelled", "CancelledError")

    async with sessions() as blocker:
        await blocker.scalar(
            select(ResearchJob).where(ResearchJob.id == job.id).with_for_update()
        )
        try:
            with pytest.raises(DBAPIError, match="lock timeout"):
                await asyncio.wait_for(store.record_failure(claim, failure), 2)
        finally:
            await blocker.rollback()

    async with sessions() as session:
        execution = await session.get(QuestionExecution, claim.execution_id)
        attempt = await session.get(QuestionExecutionAttempt, claim.attempt_id)
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        execution.claim_expires_at = expired
        execution.started_at = expired - timedelta(seconds=90)
        attempt.expires_at = expired
        attempt.started_at = expired - timedelta(seconds=90)
        await session.commit()
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        replacement = await repository.claim_question(
            job.id, job.user_id, batch.id, "revenue"
        )
        assert replacement is not None
        await session.commit()
    async with sessions() as session:
        attempts = await question_attempts(session, batch.id, "revenue")
        assert [(attempt.status, attempt.failure_snapshot) for attempt in attempts] == [
            ("expired", None),
            ("running", None),
        ]


async def test_active_claim_blocks_redelivery_without_changing_attempt(
    published_input, assessment_repository, assessment_configuration
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert first is not None
    assert (
        await assessment_repository.claim_question(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )
    attempts = await question_attempts(
        assessment_repository.session, batch.id, "revenue"
    )
    assert len(attempts) == 1
    assert attempts[0].token == first.token
    assert attempts[0].status == "running"
    assert (first.expires_at - first.started_at).total_seconds() == 90


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_only_claim_owner_can_publish_and_matching_retry_preserves_output(
    published_input, assessment_repository, assessment_configuration
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    claim = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    with pytest.raises(ClaimLostError):
        await assessment_repository.complete_empty_question(
            job.id, job.user_id, batch.id, "revenue", claim_token=uuid4()
        )
    completed = await assessment_repository.complete_empty_question(
        job.id, job.user_id, batch.id, "revenue", claim_token=claim.token
    )
    assert completed.execution.id == claim.execution_id
    assert completed.execution.attempt_id == claim.attempt_id
    assert (
        await assessment_repository.complete_empty_question(
            job.id, job.user_id, batch.id, "revenue", claim_token=claim.token
        )
        == completed
    )
    assert (
        await assessment_repository.claim_question(
            job.id, job.user_id, batch.id, "revenue"
        )
        is None
    )
    assert [
        a.status
        for a in await question_attempts(
            assessment_repository.session, batch.id, "revenue"
        )
    ] == ["completed"]


async def test_expiry_fences_old_failure_and_reclaim_starts_a_new_attempt(
    published_input, assessment_repository, assessment_configuration, get_session
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    # Move the database lease into the past without wall-clock sleeps.
    await get_session.execute(
        update(QuestionExecution)
        .where(QuestionExecution.id == first.execution_id)
        .values(claim_expires_at=first.started_at - timedelta(seconds=1))
    )
    with pytest.raises(ClaimLostError):
        await assessment_repository.record_failed_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=first.token,
            failure=_failure(first, "timeout", "TimeoutError"),
        )
    second = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assert second.execution_id == first.execution_id
    assert second.attempt_id != first.attempt_id
    assert second.token != first.token
    with pytest.raises(ClaimLostError):
        await assessment_repository.record_failed_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=first.token,
            failure=_failure(first),
        )
    attempts = await question_attempts(
        assessment_repository.session, batch.id, "revenue"
    )
    assert [(a.id, a.status) for a in attempts] == [
        (first.attempt_id, "expired"),
        (second.attempt_id, "running"),
    ]


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_expired_worker_cannot_publish_before_or_after_new_attempt_completes(
    published_input, assessment_repository, assessment_configuration, get_session
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    await get_session.execute(
        update(QuestionExecution)
        .where(QuestionExecution.id == first.execution_id)
        .values(claim_expires_at=first.started_at - timedelta(seconds=1))
    )
    with pytest.raises(ClaimLostError):
        await assessment_repository.complete_empty_question(
            job.id, job.user_id, batch.id, "revenue", claim_token=first.token
        )
    second = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    completed = await assessment_repository.complete_empty_question(
        job.id, job.user_id, batch.id, "revenue", claim_token=second.token
    )
    for operation in (
        assessment_repository.complete_empty_question,
        assessment_repository.record_failed_question,
    ):
        kwargs = (
            {"failure": _failure(first)}
            if operation == assessment_repository.record_failed_question
            else {}
        )
        with pytest.raises(ClaimLostError):
            await operation(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=first.token,
                **kwargs,
            )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )


async def test_failed_attempt_is_recoverable_and_preserves_history(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    await assessment_repository.record_failed_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=first.token,
        failure=_failure(first, "timeout", "TimeoutError"),
    )
    recovered = await assessment_repository.recover_batch(
        job.id,
        job.user_id,
        batch.id,
        supported_versions=SUPPORTED_VERSIONS,
    )
    assert recovered.unfinished_inputs == (first.input,)
    assert recovered.blocked_question_ids == ()
    with pytest.raises(IntegrityError, match="publication is immutable"):
        async with get_session.begin_nested():
            await get_session.execute(
                delete(QuestionExecution).where(
                    QuestionExecution.id == first.execution_id
                )
            )
    second = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    attempts = await question_attempts(
        assessment_repository.session, batch.id, "revenue"
    )
    assert [a.status for a in attempts] == ["failed", "running"]
    assert attempts[0].failure_type == "TimeoutError"
    failure = QuestionExecutionFailure.model_validate(attempts[0].failure_snapshot)
    assert failure.failure_type == "timeout"
    assert failure.error_type == "TimeoutError"
    assert failure.started_at == first.started_at
    assert attempts[1].failure_snapshot is None
    assert attempts[1].attempts_snapshot == []
    assert attempts[1].id == second.attempt_id


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_independent_sessions_compete_for_one_claim_and_duplicate_publication(
    published_input, assessment_repository, assessment_configuration, get_session
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def claim_work():
        async with sessions() as session:
            claim = await QuestionAssessmentRepository(
                session, sessions
            ).claim_question(job.id, job.user_id, batch.id, "revenue")
            await session.commit()
            return claim

    claims = await asyncio.gather(claim_work(), claim_work())
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    winner = winners[0]

    async def publish():
        async with sessions() as session:
            completed = await QuestionAssessmentRepository(
                session, sessions
            ).complete_empty_question(
                job.id, job.user_id, batch.id, "revenue", claim_token=winner.token
            )
            await session.commit()
            return completed

    first, repeated = await asyncio.gather(publish(), publish())
    assert first == repeated
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            == first
        )
        assert len(await question_attempts(session, batch.id, "revenue")) == 1


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_runner_redelivery_makes_no_second_provider_call_and_releases_transaction(
    published_input, assessment_repository, assessment_configuration, get_session
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def respond(messages, info):
        calls.append(messages)
        entered.set()
        await release.wait()
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "status": "insufficient_evidence",
                        "answer": None,
                        "assessment_rationale": "The selected text does not identify revenue sources.",
                        "missing_information": ["Revenue sources"],
                        "limitations": [],
                        "conflicts": [],
                        "findings": [],
                        "passages": [],
                    },
                )
            ]
        )

    with question_agent.override(model=FunctionModel(respond)):
        task = asyncio.create_task(
            session_question_runner(sessions).run(
                job.id, job.user_id, batch.id, "revenue"
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            # This acquires the same job lock while the first worker awaits its provider.
            with pytest.raises(QuestionWorkClaimedError):
                await asyncio.wait_for(
                    session_question_runner(sessions).run(
                        job.id, job.user_id, batch.id, "revenue"
                    ),
                    timeout=5,
                )
            async with sessions() as session:
                repository = QuestionAssessmentRepository(session, sessions)
                recovered = await repository.recover_batch(
                    job.id,
                    job.user_id,
                    batch.id,
                    supported_versions=SUPPORTED_VERSIONS,
                )
                assert recovered.blocked_question_ids == ("revenue",)
                assert recovered.unfinished_inputs == ()
            release.set()
            completed = await task
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert len(calls) == 1
    assert completed.result.status == "insufficient_evidence"


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_runner_deadline_retains_failure_and_allows_reclaim(
    published_input,
    assessment_repository,
    assessment_configuration,
    get_session,
    phase_timeout,
):

    payload = assessment_configuration.model_dump(exclude={"content_digest"})
    payload["execution_limits"]["timeout_seconds"] = 1.0
    configuration = AssessmentConfiguration.model_validate(payload)
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=configuration
    )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    timeout_scope = phase_timeout(
        agent_module, seconds=configuration.execution_limits.timeout_seconds
    )

    async def respond(messages, info):
        started.set()
        timeout_scope.reschedule(
            asyncio.get_running_loop().time()
            + configuration.execution_limits.timeout_seconds
        )
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with (
        question_agent.override(model=FunctionModel(respond)),
        pytest.raises(QuestionExecutionError) as error,
    ):
        await asyncio.wait_for(
            session_question_runner(sessions).run(
                job.id, job.user_id, batch.id, "revenue"
            ),
            timeout=10,
        )
    assert error.value.failure.failure_type == "timeout"
    assert started.is_set()
    assert cancelled.is_set()
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            is None
        )
        [failed] = await question_attempts(session, batch.id, "revenue")
        assert (failed.status, failed.failure_type) == ("failed", "QuestionTimeout")
        assert (
            QuestionExecutionFailure.model_validate(failed.failure_snapshot)
            == error.value.failure
        )
        assert (
            tuple(map(QuestionModelAttempt.model_validate, failed.attempts_snapshot))
            == error.value.failure.attempts
        )
        retained = _retained_attempt_state(failed)
        assert (
            await repository.claim_question(job.id, job.user_id, batch.id, "revenue")
            is not None
        )
        reclaimed = await question_attempts(session, batch.id, "revenue")
        row = await session.scalar(
            select(QuestionExecution).where(QuestionExecution.batch_id == batch.id)
        )
    assert error.value.failure.attempts
    assert _retained_attempt_state(reclaimed[0]) == retained
    assert reclaimed[1].status == "running"
    assert reclaimed[1].failure_snapshot is None
    # Claiming clears every outcome column that the failed attempt wrote.
    assert (row.status, row.started_at) == ("running", reclaimed[1].started_at)
    assert {
        "completed_at": row.completed_at,
        "model_messages": row.model_messages,
        "model_usage": row.model_usage,
        "provider_latency_ms": row.provider_latency_ms,
        "proposal_snapshot": row.proposal_snapshot,
        "prepared_citation_snapshot": row.prepared_citation_snapshot,
        "passage_ref_mapping": row.passage_ref_mapping,
        "attempts_snapshot": row.attempts_snapshot,
        "failure_snapshot": row.failure_snapshot,
    } == {
        "completed_at": None,
        "model_messages": None,
        "model_usage": None,
        "provider_latency_ms": None,
        "proposal_snapshot": None,
        "prepared_citation_snapshot": None,
        "passage_ref_mapping": None,
        "attempts_snapshot": [],
        "failure_snapshot": None,
    }


async def test_stale_cited_worker_cannot_publish_or_fail_newer_completed_attempt(
    published_input, assessment_repository, assessment_configuration, get_session
):

    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    await get_session.execute(
        update(QuestionExecution)
        .where(QuestionExecution.id == first.execution_id)
        .values(claim_expires_at=first.started_at - timedelta(seconds=1))
    )
    second = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    assessment, audit = cited_result(
        second.input,
        fixture_proposal("revenue"),
        batch.configuration_digest,
        started_at=second.started_at,
        completed_at=second.started_at,
    )
    with pytest.raises(ClaimLostError):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=first.token,
            assessment=assessment,
            audit=audit,
        )
    completed = await assessment_repository.complete_cited_question(
        job.id,
        job.user_id,
        batch.id,
        "revenue",
        claim_token=second.token,
        assessment=assessment,
        audit=audit,
    )
    with pytest.raises(ClaimLostError):
        await assessment_repository.complete_cited_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=first.token,
            assessment=assessment,
            audit=audit,
        )
    with pytest.raises(ClaimLostError):
        await assessment_repository.record_failed_question(
            job.id,
            job.user_id,
            batch.id,
            "revenue",
            claim_token=first.token,
            failure=_failure(first),
        )
    assert (
        await assessment_repository.get_assessment(
            job.id, job.user_id, batch.id, "revenue"
        )
        == completed
    )
    assert [
        a.status
        for a in await question_attempts(
            assessment_repository.session, batch.id, "revenue"
        )
    ] == ["expired", "completed"]


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_independent_reclaim_fences_stale_cited_publication_and_failure(
    published_input, assessment_repository, assessment_configuration, get_session
):
    _, job, packet, *_ = published_input
    batch = await assessment_repository.ensure_batch(
        job.id, job.user_id, packet.id, configuration=assessment_configuration
    )
    first = await assessment_repository.claim_question(
        job.id, job.user_id, batch.id, "revenue"
    )
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    start = asyncio.Event()

    async def claim_work():
        await start.wait()
        async with sessions() as session:
            claim = await QuestionAssessmentRepository(
                session, sessions
            ).claim_question(job.id, job.user_id, batch.id, "revenue")
            await session.commit()
            return claim

    await get_session.execute(
        update(QuestionExecution)
        .where(QuestionExecution.id == first.execution_id)
        .values(claim_expires_at=first.started_at - timedelta(seconds=1))
    )
    await get_session.commit()
    assessment, audit = cited_result(
        first.input,
        fixture_proposal("revenue"),
        batch.configuration_digest,
        started_at=first.started_at,
        completed_at=first.started_at,
    )

    async def stale_publish():
        await start.wait()
        async with sessions() as session:
            await QuestionAssessmentRepository(
                session, sessions
            ).complete_cited_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=first.token,
                assessment=assessment,
                audit=audit,
            )
            await session.commit()

    async def stale_fail():
        await start.wait()
        async with sessions() as session:
            await QuestionAssessmentRepository(
                session, sessions
            ).record_failed_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=first.token,
                failure=_failure(first),
            )
            await session.commit()

    pending = [
        asyncio.create_task(operation())
        for operation in (claim_work, stale_publish, stale_fail)
    ]
    start.set()
    second, rejected_publication, rejected_failure = await asyncio.gather(
        *pending, return_exceptions=True
    )
    assert second is not None and not isinstance(second, BaseException)
    assert isinstance(rejected_publication, ClaimLostError)
    assert isinstance(rejected_failure, ClaimLostError)
    assert second.execution_id == first.execution_id
    assert second.attempt_id != first.attempt_id

    current, current_audit = cited_result(
        second.input,
        fixture_proposal("revenue"),
        batch.configuration_digest,
        started_at=first.started_at,
        completed_at=first.started_at,
    )

    async def publish_current():
        async with sessions() as session:
            completed = await QuestionAssessmentRepository(
                session, sessions
            ).complete_cited_question(
                job.id,
                job.user_id,
                batch.id,
                "revenue",
                claim_token=second.token,
                assessment=current,
                audit=current_audit,
            )
            await session.commit()
            return completed

    completed, repeated = await asyncio.gather(publish_current(), publish_current())
    assert repeated == completed
    for operation in (stale_publish, stale_fail):
        with pytest.raises(ClaimLostError):
            await operation()
    async with sessions() as session:
        repository = QuestionAssessmentRepository(session, sessions)
        assert (
            await repository.get_assessment(job.id, job.user_id, batch.id, "revenue")
            == completed
        )
        assert [
            (a.id, a.status)
            for a in await question_attempts(session, batch.id, "revenue")
        ] == [(first.attempt_id, "expired"), (second.attempt_id, "completed")]
