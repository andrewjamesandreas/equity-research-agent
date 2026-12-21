"""Durable memo orchestration through the public runner and injected boundaries."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from app.agents import model_requests
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
)
from app.services.research_jobs.research_memo.runs import (
    EligibleMemoWork,
    MemoClaim,
    MemoPersistenceUnavailableError,
    SavedMemoSuccess,
    SavedResearchMemoRun,
)
from app.services.research_jobs.research_memo.runner import ResearchMemoRunner
from app.services.research_jobs.research_memo.writer import MemoWriterResult
from memo_run_fixtures import span_projection
from test_research_memo_inputs import assemble, complete_set  # noqa: F401


@pytest.fixture
def selected_run(complete_set):  # noqa: F811
    inputs = assemble(complete_set)
    return SavedResearchMemoRun(
        id=UUID(int=40),
        inputs=inputs,
        input_digest=inputs.content_digest,
        configuration=initial_filings_only_configuration(),
        status="pending",
        created_at=datetime.now(timezone.utc),
        completed_at=None,
        output=None,
        cited_passages=(),
        failure=None,
    )


class MemoStore:
    def __init__(self, run):
        self.run = run
        now = datetime.now(timezone.utc)
        self.work = EligibleMemoWork(
            run,
            MemoClaim(UUID(int=41), UUID(int=42), now, now + timedelta(seconds=210)),
        )
        self.execution = None

    async def claim(
        self,
        research_job_id,
        user_id,
        batch_id,
        assessment_set_id,
        *,
        observed_claim=None,
    ):
        return (
            SavedMemoSuccess(self.run) if self.run.status == "completed" else self.work
        )

    async def publish(self, work, result, execution):
        assert work.claim.token == UUID(int=42)
        self.execution = execution
        self.run = replace(
            self.run,
            status="completed",
            output=result.output,
            completed_at=execution.completed_at,
        )
        return self.run


async def test_runner_publishes_known_usage_and_reuses_saved_success(selected_run):
    store = MemoStore(selected_run)
    calls = []
    output = ResearchMemoOutput(
        research_memo="Saved business memo.", assumptions=[], ranked_research_backlog=[]
    )

    async def writer(*, inputs, configuration):
        calls.append((inputs, configuration))
        return MemoWriterResult(
            output, {"requests": 1, "input_tokens": 120, "output_tokens": 20}
        )

    runner = ResearchMemoRunner(store, writer)
    context = selected_run.inputs.context
    first = await runner.run(
        context.research_job_id,
        context.owner_user_id,
        context.assessment_batch_id,
        selected_run.inputs.assessment_set_id,
    )
    second = await runner.run(
        context.research_job_id,
        context.owner_user_id,
        context.assessment_batch_id,
        selected_run.inputs.assessment_set_id,
    )
    assert first == second == SavedMemoSuccess(store.run)
    assert calls == [(selected_run.inputs, selected_run.configuration)]
    assert store.execution.model_usage == {
        "requests": 1,
        "input_tokens": 120,
        "output_tokens": 20,
    }
    assert store.execution.started_at <= store.execution.completed_at


@pytest.mark.parametrize("cancelled", [False, True])
async def test_writer_failure_retains_usage_and_cancellation_control_flow(
    selected_run, cancelled
):
    from app.services.research_jobs.research_memo.execution_limits import (
        MemoExecutionCancelled,
        MemoExecutionError,
    )
    from app.services.research_jobs.research_memo.runs import (
        MemoFailureOutcome,
        ResearchMemoFailure,
    )

    store = MemoStore(selected_run)
    failure = ResearchMemoFailure(
        failure_type="cancelled" if cancelled else "budget_exhausted",
        error_type="TestFailure",
        message="Bounded writer stopped.",
        occurred_at=datetime.now(timezone.utc),
    )
    usage = {"requests": 2, "input_tokens": 200}

    async def record_failure(work, failure, execution):
        store.execution = execution
        store.run = replace(
            store.run,
            status="failed",
            failure=failure,
            completed_at=execution.completed_at,
        )
        return store.run

    store.record_failure = record_failure

    writer_error = (MemoExecutionCancelled if cancelled else MemoExecutionError)(
        failure, usage
    )

    async def writer(**kwargs):
        raise writer_error

    runner = ResearchMemoRunner(store, writer)
    context = selected_run.inputs.context
    args = (
        context.research_job_id,
        context.owner_user_id,
        context.assessment_batch_id,
        selected_run.inputs.assessment_set_id,
    )
    if cancelled:
        with pytest.raises(MemoExecutionCancelled) as caught:
            await runner.run(*args)
        assert caught.value.__cause__ is writer_error
    else:
        outcome = await runner.run(*args)
        assert outcome == MemoFailureOutcome(selected_run.id, failure, True)
    assert store.run.failure == failure
    assert store.execution.model_usage == usage


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("foreign owner"),
        ValueError("corrupt input"),
        ConnectionError("passage read failed"),
    ],
)
async def test_unrelated_writer_errors_propagate_without_memo_failure(
    selected_run, error
):
    store = MemoStore(selected_run)

    async def writer(**kwargs):
        raise error

    context = selected_run.inputs.context
    with pytest.raises(type(error), match=str(error)):
        await ResearchMemoRunner(store, writer).run(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            selected_run.inputs.assessment_set_id,
        )
    assert store.execution is None
    assert store.run.status == "pending"


async def test_publication_outage_retains_completed_call_usage_even_if_failure_write_is_unavailable(
    selected_run, caplog
):
    from app.services.research_jobs.research_memo.runs import MemoFailureOutcome

    store = MemoStore(selected_run)
    output = ResearchMemoOutput(
        research_memo="Business memo.", assumptions=[], ranked_research_backlog=[]
    )

    async def writer(**kwargs):
        return MemoWriterResult(output, {"requests": 1, "input_tokens": 123})

    async def publish(*args):
        raise MemoPersistenceUnavailableError("publication unavailable")

    async def record_failure(work, failure, execution):
        store.execution = execution
        raise MemoPersistenceUnavailableError("failure write unavailable")

    store.publish, store.record_failure = publish, record_failure
    context = selected_run.inputs.context
    outcome = await ResearchMemoRunner(store, writer).run(
        context.research_job_id,
        context.owner_user_id,
        context.assessment_batch_id,
        selected_run.inputs.assessment_set_id,
    )
    assert isinstance(outcome, MemoFailureOutcome)
    assert outcome.recorded is False
    assert outcome.failure.failure_type == "publication_failure"
    assert store.execution.model_usage == {"requests": 1, "input_tokens": 123}
    assert str(selected_run.id) in caplog.text
    assert "Could not retain memo failure" in caplog.text


async def test_cleanup_deadline_closes_work_and_preserves_cancellation(
    selected_run, monkeypatch, caplog
):
    import asyncio
    import app.services.research_jobs.research_memo.runner as runner_module
    from app.services.research_jobs.research_memo.execution_limits import (
        MemoExecutionCancelled,
        MemoExecutionError,
    )
    from app.services.research_jobs.research_memo.runs import ResearchMemoFailure

    entered, closed = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(runner_module, "FAILURE_CLEANUP_SECONDS", 0.05)
    store = MemoStore(selected_run)
    failure = ResearchMemoFailure(
        failure_type="timeout",
        error_type="TimeoutError",
        message="Writer timed out.",
        occurred_at=datetime.now(timezone.utc),
    )

    async def writer(**kwargs):
        raise MemoExecutionError(failure, {"requests": 1})

    async def record_failure(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    store.record_failure = record_failure
    context = selected_run.inputs.context
    task = asyncio.create_task(
        ResearchMemoRunner(store, writer).run(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            selected_run.inputs.assessment_set_id,
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(MemoExecutionCancelled):
        await task
    assert closed.is_set()
    assert "Could not retain memo failure" in caplog.text


async def test_failure_write_finishes_through_repeated_cancellation(selected_run):
    import asyncio
    from app.services.research_jobs.research_memo.execution_limits import (
        MemoExecutionCancelled,
        MemoExecutionError,
    )
    from app.services.research_jobs.research_memo.runs import ResearchMemoFailure

    entered, release = asyncio.Event(), asyncio.Event()
    store = MemoStore(selected_run)
    failure = ResearchMemoFailure(
        failure_type="budget_exhausted",
        error_type="TestFailure",
        message="Bounded writer stopped.",
        occurred_at=datetime.now(timezone.utc),
    )

    async def writer(**kwargs):
        raise MemoExecutionError(failure, {"requests": 1})

    async def record_failure(work, failure, execution):
        entered.set()
        await release.wait()
        store.run = replace(store.run, status="failed", failure=failure)
        return store.run

    store.record_failure = record_failure
    context = selected_run.inputs.context
    task = asyncio.create_task(
        ResearchMemoRunner(store, writer).run(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            selected_run.inputs.assessment_set_id,
        )
    )
    await entered.wait()
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
    release.set()

    with pytest.raises(MemoExecutionCancelled) as caught:
        await task
    assert isinstance(caught.value.__cause__, asyncio.CancelledError)
    assert caught.value.failure == failure
    assert store.run.failure == failure


@pytest.mark.parametrize("reason", ["terminal", "lost_claim"])
async def test_publication_authority_errors_keep_their_distinction(
    selected_run, reason
):
    from database.crud.claims import ClaimLostError, ResearchJobInactiveError

    store = MemoStore(selected_run)
    error_type = ResearchJobInactiveError if reason == "terminal" else ClaimLostError

    async def writer(**kwargs):
        return MemoWriterResult(
            ResearchMemoOutput(
                research_memo="Business memo.",
                assumptions=[],
                ranked_research_backlog=[],
            ),
            {"requests": 1},
        )

    async def publish(*args):
        raise error_type("Write no longer authorized")

    store.publish = publish
    context = selected_run.inputs.context
    with pytest.raises(error_type):
        await ResearchMemoRunner(store, writer).run(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            selected_run.inputs.assessment_set_id,
        )
    assert store.run.status == "pending"


@pytest.mark.parametrize(
    "primary", ["success", "failure", "cancelled", "failure_cancelled_during_close"]
)
async def test_transport_cleanup_preserves_result_or_primary_failure(
    selected_run, monkeypatch, caplog, primary
):
    import asyncio
    import contextlib
    from types import SimpleNamespace
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage
    from app.services.research_jobs.research_memo.execution_limits import (
        MemoExecutionCancelled,
        MemoExecutionError,
    )
    import app.services.research_jobs.research_memo.request as request_module
    import app.services.research_jobs.research_memo.writer as writer_module

    closed = asyncio.Event()

    async def close():
        try:
            if primary == "success":
                await asyncio.Event().wait()
            if primary == "failure_cancelled_during_close":
                raise asyncio.CancelledError()
            raise RuntimeError("Cleanup failed")
        finally:
            closed.set()

    async def respond(messages, info):
        if primary.startswith("failure"):
            raise ModelHTTPError(401, "fake-model", "Test credentials rejected")
        if primary == "cancelled":
            raise asyncio.CancelledError()
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": "Business memo. [[passage:Q1.E1-S1]]",
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ],
            usage=RequestUsage(input_tokens=120, output_tokens=20),
        )

    monkeypatch.setattr(writer_module, "TRANSPORT_CLEANUP_SECONDS", 0.01)
    monkeypatch.setattr(
        model_requests,
        "litellm_provider",
        lambda: SimpleNamespace(client=SimpleNamespace(close=close)),
    )
    monkeypatch.setattr(
        model_requests,
        "litellm_model",
        lambda *args, **kwargs: FunctionModel(respond),
    )

    async def load_sec_projection(inputs, repository):
        return span_projection(inputs)

    monkeypatch.setattr(request_module, "load_sec_projection", load_sec_projection)
    call = writer_module.write_memo
    kwargs = {
        "inputs": selected_run.inputs,
        "configuration": selected_run.configuration,
        "load_sec_excerpts": request_module.session_sec_excerpts(
            contextlib.nullcontext
        ),
    }
    if primary == "success":
        result = await call(**kwargs)
        assert result.output.research_memo.startswith("Business memo.")
        assert result.model_usage["requests"] == 1
        assert result.model_usage["input_tokens"] == 120
        assert result.model_usage["output_tokens"] == 20
    else:
        with pytest.raises(
            MemoExecutionCancelled
            if primary in {"cancelled", "failure_cancelled_during_close"}
            else MemoExecutionError
        ) as captured:
            await call(**kwargs)
        assert captured.value.failure.failure_type == (
            "cancelled"
            if primary in {"cancelled", "failure_cancelled_during_close"}
            else "provider_failure"
        )
        assert captured.value.model_usage["requests"] == 1
    assert closed.is_set()
    assert "Memo provider cleanup failed" in caplog.text


@pytest.mark.parametrize(
    "kind", ["database", "ownership", "corruption", "missing_prompt"]
)
async def test_session_store_translates_only_database_availability(selected_run, kind):
    from contextlib import asynccontextmanager
    from sqlalchemy.exc import OperationalError
    from app.services.research_jobs.research_memo.runs import (
        MemoPersistenceUnavailableError,
    )
    from app.services.research_jobs.research_memo.runner import (
        SessionMemoRunStore,
    )

    error = {
        "database": OperationalError("SELECT", {}, RuntimeError("Disconnected")),
        "ownership": PermissionError("Foreign job"),
        "corruption": ValueError("Corrupt retained input"),
        "missing_prompt": FileNotFoundError("Missing tracked prompt"),
    }[kind]

    @asynccontextmanager
    async def unavailable_sessions():
        raise error
        yield  # pragma: no cover - model the session context-manager boundary

    store = SessionMemoRunStore(
        unavailable_sessions, configuration_factory=initial_filings_only_configuration
    )
    context = selected_run.inputs.context
    expected = MemoPersistenceUnavailableError if kind == "database" else type(error)
    with pytest.raises(expected) as caught:
        await store.claim(
            context.research_job_id,
            context.owner_user_id,
            context.assessment_batch_id,
            selected_run.inputs.assessment_set_id,
        )
    if kind == "database":
        assert caught.value.__cause__ is error
    else:
        assert caught.value is error
