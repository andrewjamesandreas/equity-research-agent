# ruff: noqa: F811 - reuse the published memo fixture

"""Memo claim-to-publication and contention through real short PostgreSQL sessions."""

import asyncio
from functools import partial

import pytest
from sqlalchemy import event
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.agents import model_requests
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    initial_configuration,
)
from app.services.research_jobs.research_memo.runner import (
    ResearchMemoRunner,
    SessionMemoRunStore,
)
from app.services.research_jobs.research_memo.request import session_sec_excerpts
from app.services.research_jobs.research_memo.writer import (
    MemoWriterResult,
    write_memo,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.runs import (
    EligibleMemoWork,
    SavedMemoSuccess,
)
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobWorkflowVersion,
    Status,
)

import financial_memo_fixtures as financial_memos
from claim_helpers import expire_memo_claim, memo_attempts

selected = financial_memos.selected
completed_batch = financial_memos.completed_batch
set_repository = financial_memos.set_repository
valid_research_job_id = financial_memos.valid_research_job_id
publications = financial_memos.publications
repository = financial_memos.repository

pytestmark = [
    pytest.mark.parametrize("get_session", ["committed"], indirect=True),
    pytest.mark.parametrize("published_input", ["empty"], indirect=True),
]


@pytest.fixture
def assessment_configuration() -> AssessmentConfiguration:
    """Assess with span citations, which every runnable memo writer requires."""
    return initial_configuration()


@pytest.fixture
def research_job_workflow_version():
    return ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2


@pytest.fixture
def memo_scope(publications):
    """Return the owned publication identities and independent session factory."""
    scope, _, _, sessions = publications
    return scope, sessions


def runner_args(scope):
    return tuple(
        scope[name]
        for name in ("research_job_id", "user_id", "batch_id", "assessment_set_id")
    )


def memo_store(scope, sessions, store_class=SessionMemoRunStore, **kwargs):
    kwargs.setdefault("configuration_factory", initial_financial_configuration)
    return store_class(
        sessions,
        financial_analysis_set_id=scope["financial_analysis_set_id"],
        **kwargs,
    )


def unavailable_defaults():
    raise AssertionError("Recovery must not consult current prompts or defaults")


async def test_preparation_publishes_without_open_sessions_and_reuses_after_interruption(
    memo_scope, monkeypatch
):
    scope, memo_sessions = memo_scope
    configuration = initial_financial_configuration()
    checked_out = 0

    def checkout(*args):
        nonlocal checked_out
        checked_out += 1

    def checkin(*args):
        nonlocal checked_out
        checked_out -= 1

    pool = memo_sessions.kw["bind"].sync_engine.pool
    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    calls = 0

    def respond(messages, info):
        nonlocal calls
        assert checked_out == 0
        calls += 1
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": "## Business\nNo selected evidence.",
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    providers = []

    def model_factory(provider_route, model_alias, provider):
        assert model_alias == configuration.model_alias
        providers.append(provider)
        return FunctionModel(respond)

    monkeypatch.setattr(model_requests, "litellm_model", model_factory)
    writer = partial(write_memo, load_sec_excerpts=session_sec_excerpts(memo_sessions))

    try:
        saved = await ResearchMemoRunner(
            memo_store(
                scope, memo_sessions, configuration_factory=lambda: configuration
            ),
            writer,
        ).run(*runner_args(scope))
        # Delivery interruption after the committed success must reuse it even if
        # current settings/prompt loading has become unavailable.
        reused = await ResearchMemoRunner(
            memo_store(
                scope, memo_sessions, configuration_factory=unavailable_defaults
            ),
            writer,
        ).run(*runner_args(scope))
        assert isinstance(saved, SavedMemoSuccess)
        assert saved == reused
        assert calls == 1
        assert len(providers) == 1 and providers[0].client.is_closed()
        async with memo_sessions() as session:
            attempts = await memo_attempts(session, saved.run.id)
            assert len(attempts) == 1
            assert attempts[0].execution_snapshot["model_usage"]["requests"] == 1
            assert attempts[0].status == "completed"
            job = await session.get(ResearchJob, scope["research_job_id"])
            assert job.status == Status.COMPLETED
        assert checked_out == 0
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)


async def test_live_contention_observes_saved_outcome_without_second_writer(
    memo_scope,
):
    scope, memo_sessions = memo_scope
    started, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def writer(**kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        from app.services.research_jobs.research_memo.output import (
            ResearchMemoOutput,
        )

        return MemoWriterResult(
            ResearchMemoOutput(
                research_memo="Business memo.",
                assumptions=[],
                ranked_research_backlog=[],
            ),
            {"requests": 1},
        )

    class ObservedStore(SessionMemoRunStore):
        async def claim(self, *args, **kwargs):
            result = await super().claim(*args, **kwargs)
            from app.services.research_jobs.research_memo.runs import (
                ActiveMemoClaim,
            )

            if isinstance(result, ActiveMemoClaim):
                waiting.set()
            return result

    runner = ResearchMemoRunner(memo_store(scope, memo_sessions, ObservedStore), writer)
    args = runner_args(scope)
    pool = memo_sessions.kw["bind"].sync_engine.pool
    fixture_connections = pool.checkedout()
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(runner.run(*args))
        await started.wait()
        second = tasks.create_task(runner.run(*args))
        await waiting.wait()
        assert pool.checkedout() == fixture_connections
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        waiting.clear()
        third = tasks.create_task(runner.run(*args))
        await waiting.wait()
        release.set()
    assert first.result() == third.result()
    assert isinstance(first.result(), SavedMemoSuccess)
    assert calls == 1
    run_id = first.result().run.id
    async with memo_sessions() as session:
        attempts = await memo_attempts(session, run_id)
        assert len(attempts) == 1
        assert attempts[0].status == "completed"
        assert attempts[0].execution_snapshot["model_usage"] == {"requests": 1}


async def test_expired_work_uses_original_pins(memo_scope):
    from app.services.research_jobs.research_memo.output import ResearchMemoOutput

    scope, memo_sessions = memo_scope
    claimed = await memo_store(scope, memo_sessions).claim(*runner_args(scope))
    assert isinstance(claimed, EligibleMemoWork)
    run = claimed.run
    store = memo_store(scope, memo_sessions, configuration_factory=unavailable_defaults)
    args = runner_args(scope)
    await expire_memo_claim(memo_sessions, run.id)
    observed = []

    async def writer(*, inputs, configuration):
        observed.append((inputs, configuration))
        return MemoWriterResult(
            ResearchMemoOutput(
                research_memo="Recovered original memo.",
                assumptions=[],
                ranked_research_backlog=[],
            ),
            {"requests": 1},
        )

    saved = await ResearchMemoRunner(store, writer).run(*args)
    assert isinstance(saved, SavedMemoSuccess)
    assert observed == [(run.inputs, run.configuration)]
    async with memo_sessions() as session:
        attempts = await memo_attempts(session, run.id)
        assert [attempt.status for attempt in attempts] == ["expired", "completed"]
        assert attempts[0].execution_snapshot is None


async def test_cancellation_after_successful_commit_preserves_reuse(memo_scope):
    from app.services.research_jobs.research_memo.output import ResearchMemoOutput
    from app.services.research_jobs.research_memo.execution_limits import (
        MemoExecutionCancelled,
    )

    scope, memo_sessions = memo_scope
    calls = 0

    async def writer(**kwargs):
        nonlocal calls
        calls += 1
        return MemoWriterResult(
            ResearchMemoOutput(
                research_memo="Saved before interruption.",
                assumptions=[],
                ranked_research_backlog=[],
            ),
            {"requests": 1, "output_tokens": 20},
        )

    class InterruptedPublication(SessionMemoRunStore):
        async def publish(self, *args):
            await super().publish(*args)
            raise asyncio.CancelledError()

    args = runner_args(scope)
    with pytest.raises(MemoExecutionCancelled) as cancelled:
        await ResearchMemoRunner(
            memo_store(scope, memo_sessions, InterruptedPublication), writer
        ).run(*args)
    assert cancelled.value.model_usage == {"requests": 1, "output_tokens": 20}
    reused = await ResearchMemoRunner(memo_store(scope, memo_sessions), writer).run(
        *args
    )
    assert isinstance(reused, SavedMemoSuccess)
    assert reused.run.output.research_memo == "Saved before interruption."
    assert calls == 1
    async with memo_sessions() as session:
        attempts = await memo_attempts(session, reused.run.id)
        assert len(attempts) == 1
        assert attempts[0].status == "completed"
        assert attempts[0].failure_snapshot is None
        assert attempts[0].execution_snapshot["model_usage"] == {
            "requests": 1,
            "output_tokens": 20,
        }
