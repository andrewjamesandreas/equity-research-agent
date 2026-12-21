"""Financial memo publication owns the versioned job's terminal transition."""

import asyncio
from datetime import datetime, timezone

import pytest

from app.services.research_jobs.research_memo.execution_limits import (
    MemoExecutionCancelled,
    MemoExecutionError,
)
from app.services.research_jobs.research_memo.runner import (
    ResearchMemoRunner,
    SessionMemoRunStore,
)
from app.services.research_jobs.research_memo.writer import MemoWriterResult
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.runs import (
    ActiveMemoClaim,
    EligibleMemoWork,
    MemoExecutionDiagnostics,
    MemoFailureOutcome,
    MemoPersistenceUnavailableError,
    MemoPublication,
    ResearchMemoFailure,
    SavedMemoSuccess,
    TerminalMemoJob,
)

from database.crud.claims import ClaimLostError, ResearchJobInactiveError
from database.research_jobs.models import ResearchJob, Status
from database.crud.research_jobs.jobs import ResearchJobRepository

import financial_memo_fixtures as financial_memos
from claim_helpers import expire_memo_claim, memo_attempts

selected = financial_memos.selected
completed_batch = financial_memos.completed_batch
set_repository = financial_memos.set_repository
valid_research_job_id = financial_memos.valid_research_job_id
publications = financial_memos.publications
financial_run = financial_memos.financial_run
research_job_workflow_version = financial_memos.research_job_workflow_version
assessment_configuration = financial_memos.assessment_configuration

pytestmark = [
    pytest.mark.parametrize("get_session", ["committed"], indirect=True),
    pytest.mark.parametrize("published_input", ["empty"], indirect=True),
]


async def job_status(sessions, scope):
    async with sessions() as session:
        job = await ResearchJobRepository(session).get_by_id_private(
            scope["research_job_id"], scope["user_id"]
        )
        return job.status


def failure(claimed, kind="provider_failure"):
    return ResearchMemoFailure(
        failure_type=kind,
        error_type="ModelHTTPError" if kind == "provider_failure" else "CancelledError",
        message="The bounded invocation did not finish.",
        occurred_at=claimed.claim.started_at,
    )


def execution(claimed):
    return MemoExecutionDiagnostics(
        started_at=claimed.claim.started_at,
        completed_at=claimed.claim.started_at,
        model_usage={"requests": 1},
    )


def store_for(scope, sessions, store_class=SessionMemoRunStore):
    return store_class(
        sessions,
        financial_analysis_set_id=scope["financial_analysis_set_id"],
        configuration_factory=initial_financial_configuration,
    )


def runner_args(scope):
    return tuple(
        scope[name]
        for name in ("research_job_id", "user_id", "batch_id", "assessment_set_id")
    )


async def successful_writer(**kwargs):
    return MemoWriterResult(financial_memos.memo(), {"requests": 1})


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_interrupted_transaction_rolls_back_memo_and_job_until_original_claim_retries(
    financial_run, outcome
):
    scope, _, sessions, claimed = financial_run
    with pytest.raises(RuntimeError, match="Interrupted"):
        async with sessions() as session, session.begin():
            repository = financial_memos.repository(session, sessions)
            if outcome == "success":
                await repository.publish(
                    scope["research_job_id"],
                    scope["user_id"],
                    claimed.run.id,
                    publication=MemoPublication.for_run(
                        claimed.run, financial_memos.memo()
                    ),
                    claim_token=claimed.claim.token,
                )
            else:
                await repository.record_failure(
                    scope["research_job_id"],
                    scope["user_id"],
                    claimed.run.id,
                    failure=failure(claimed),
                    claim_token=claimed.claim.token,
                )
            raise RuntimeError("Interrupted before commit")
    async with sessions() as session:
        repository = financial_memos.repository(session, sessions)
        saved = await repository.get_for_research_job(
            scope["research_job_id"], scope["user_id"]
        )
        attempts = await memo_attempts(session, claimed.run.id)
    assert saved.status == "pending"
    assert saved.output is None and saved.failure is None
    assert saved.inputs == claimed.run.inputs
    assert saved.configuration == claimed.run.configuration
    assert attempts[0].status == "running"
    assert await job_status(sessions, scope) == Status.PENDING

    async with sessions() as session, session.begin():
        repository = financial_memos.repository(session, sessions)
        if outcome == "success":
            retried = await repository.publish(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                publication=MemoPublication.for_run(
                    claimed.run, financial_memos.memo()
                ),
                claim_token=claimed.claim.token,
            )
        else:
            retried = await repository.record_failure(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                failure=failure(claimed),
                claim_token=claimed.claim.token,
            )
        assert await job_status(sessions, scope) == Status.PENDING
    assert retried.status == ("completed" if outcome == "success" else "failed")
    assert await job_status(sessions, scope) == (
        Status.COMPLETED if outcome == "success" else Status.FAILED
    )


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_expired_claim_cannot_fail_job(financial_run):
    scope, _, sessions, original = financial_run
    await expire_memo_claim(sessions, original.run.id)
    async with sessions() as session, session.begin():
        with pytest.raises(ClaimLostError):
            await financial_memos.repository(session, sessions).record_failure(
                scope["research_job_id"],
                scope["user_id"],
                original.run.id,
                claim_token=original.claim.token,
                failure=failure(original),
            )
    assert await job_status(sessions, scope) == Status.PENDING


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_ambiguous_commit_recovers_success_and_job_without_regeneration(
    publications,
):
    scope, _, _, sessions = publications

    class AmbiguousCommit(SessionMemoRunStore):
        async def publish(self, *args):
            await super().publish(*args)
            raise MemoPersistenceUnavailableError("Connection lost after commit")

    first = await ResearchMemoRunner(
        store_for(scope, sessions, AmbiguousCommit), successful_writer
    ).run(*runner_args(scope))

    async def forbidden_writer(**kwargs):
        pytest.fail("Committed output must be reused")

    second = await ResearchMemoRunner(store_for(scope, sessions), forbidden_writer).run(
        *runner_args(scope)
    )
    assert isinstance(first, SavedMemoSuccess)
    assert first == second
    assert await job_status(sessions, scope) == Status.COMPLETED
    async with sessions() as session:
        attempts = await memo_attempts(session, first.run.id)
    assert len(attempts) == 1
    assert attempts[0].status == "completed"
    assert attempts[0].failure_snapshot is None
    assert attempts[0].execution_snapshot["model_usage"] == {"requests": 1}


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_observed_old_cancelled_failure_does_not_fail_new_live_attempt(
    publications,
):
    scope, _, _, sessions = publications
    store = store_for(scope, sessions)
    original = await store.claim(*runner_args(scope))
    assert isinstance(original, EligibleMemoWork)
    await store.record_failure(
        original, failure(original, "cancelled"), execution(original)
    )
    newer = await store.claim(*runner_args(scope))
    assert isinstance(newer, EligibleMemoWork)
    assert newer.claim.token != original.claim.token
    observed = await store.claim(*runner_args(scope), observed_claim=original.claim)
    assert isinstance(observed, MemoFailureOutcome) and observed.recorded
    assert observed.failure.failure_type == "cancelled"
    current = await store.claim(*runner_args(scope))
    assert isinstance(current, ActiveMemoClaim)
    assert current.claim == newer.claim
    assert await job_status(sessions, scope) == Status.PENDING


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
@pytest.mark.parametrize("after_commit", [False, True])
async def test_cancellation_preserves_control_flow_and_durable_job_state(
    publications, after_commit
):
    scope, _, _, sessions = publications

    class CancelledPublication(SessionMemoRunStore):
        async def publish(self, *args):
            if after_commit:
                await super().publish(*args)
            raise asyncio.CancelledError()

    with pytest.raises(MemoExecutionCancelled) as cancelled:
        await ResearchMemoRunner(
            store_for(scope, sessions, CancelledPublication), successful_writer
        ).run(*runner_args(scope))
    assert cancelled.value.failure.failure_type == "cancelled"
    assert await job_status(sessions, scope) == (
        Status.COMPLETED if after_commit else Status.PENDING
    )


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_terminal_job_stops_claims_and_live_writers_and_keeps_its_state(
    financial_run,
):
    scope, _, sessions, claimed = financial_run
    job_id, user_id, run_id = scope["research_job_id"], scope["user_id"], claimed.run.id
    async with sessions() as session, session.begin():
        (await session.get(ResearchJob, job_id)).status = Status.FAILED
    with pytest.raises(ResearchJobInactiveError):
        await store_for(scope, sessions).publish(
            claimed, await successful_writer(), execution(claimed)
        )
    assert isinstance(
        await store_for(scope, sessions).claim(*runner_args(scope)), TerminalMemoJob
    )
    async with sessions() as session, session.begin():
        repository = financial_memos.repository(session, sessions)
        with pytest.raises(ResearchJobInactiveError):
            await repository.record_failure(
                job_id,
                user_id,
                run_id,
                failure=failure(claimed),
                claim_token=claimed.claim.token,
            )
    async with sessions() as session:
        repository = financial_memos.repository(session, sessions)
        attempts = await memo_attempts(session, run_id)
        saved = await repository.get_for_research_job(job_id, user_id)
    assert [attempt.status for attempt in attempts] == ["running"]
    assert saved.output is None and saved.failure is None
    assert await job_status(sessions, scope) == Status.FAILED


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_durable_writer_failure_fails_job_and_retains_known_usage(publications):
    scope, _, _, sessions = publications

    async def writer(*, inputs, configuration):
        raise MemoExecutionError(
            ResearchMemoFailure(
                failure_type="provider_failure",
                error_type="ModelHTTPError",
                message="Provider unavailable after bounded retries.",
                occurred_at=datetime.now(timezone.utc),
            ),
            {"requests": 2, "input_tokens": 100},
        )

    result = await ResearchMemoRunner(store_for(scope, sessions), writer).run(
        *runner_args(scope)
    )
    assert isinstance(result, MemoFailureOutcome)
    assert result.recorded
    assert await job_status(sessions, scope) == Status.FAILED
    async with sessions() as session:
        attempts = await memo_attempts(session, result.run_id)
    assert attempts[0].execution_snapshot["model_usage"] == {
        "requests": 2,
        "input_tokens": 100,
    }


@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_concurrent_financial_deliveries_share_one_writer_and_completion(
    publications,
):
    scope, _, _, sessions = publications
    started, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def writer(**kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await successful_writer()

    class ObservedStore(SessionMemoRunStore):
        async def claim(self, *args, **kwargs):
            result = await super().claim(*args, **kwargs)
            if isinstance(result, ActiveMemoClaim):
                waiting.set()
            return result

    runner = ResearchMemoRunner(store_for(scope, sessions, ObservedStore), writer)
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(runner.run(*runner_args(scope)))
        await started.wait()
        second = tasks.create_task(runner.run(*runner_args(scope)))
        await waiting.wait()
        release.set()
    assert first.result() == second.result()
    assert calls == 1
    assert await job_status(sessions, scope) == Status.COMPLETED
