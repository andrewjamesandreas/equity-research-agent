"""One question's claim and failure cleanup over an in-memory store."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionCancelled,
    QuestionExecutionFailure,
)
from app.services.research_jobs.question_assessment.assessment_set import (
    SecQuestionAssessmentRunner,
)
from database.crud.claims import ClaimLostError, ResearchJobInactiveError
from database.crud.question_assessment.question_assessments import (
    CompletedQuestionAssessment,
)


def _claim(evidence=()):
    return SimpleNamespace(
        token=uuid4(),
        execution_id=uuid4(),
        question_id="revenue",
        input=SimpleNamespace(evidence=evidence, content_digest="a" * 64),
        batch=SimpleNamespace(
            id=uuid4(),
            context=SimpleNamespace(research_job_id=uuid4(), owner_user_id=uuid4()),
            configuration=SimpleNamespace(
                provider_route="litellm/openai", uses_span_ids=False
            ),
        ),
    )


class InMemoryQuestionStore:
    """Holds one claimable question; tests replace a write to inject failures."""

    def __init__(self, claim):
        self.claim = claim
        self.completed = None
        self.failures: list[QuestionExecutionFailure] = []

    async def claim_or_existing(self, research_job_id, user_id, batch_id, question_id):
        return self.completed or self.claim

    def batch_budget(self, claim):
        raise AssertionError("These questions make no model call")

    async def complete_empty(self, claim):
        self.completed = CompletedQuestionAssessment(
            id=uuid4(),
            execution=SimpleNamespace(id=claim.execution_id),
            result=SimpleNamespace(status="insufficient_evidence"),
        )
        return self.completed

    async def complete_cited(self, claim, call):
        raise AssertionError("These questions make no model call")

    async def record_failure(self, claim, failure):
        self.failures.append(failure)


def _run(runner, claim):
    context = claim.batch.context
    return runner.run(
        context.research_job_id, context.owner_user_id, claim.batch.id, "revenue"
    )


async def test_empty_evidence_commits_a_model_free_result_that_redelivery_reuses():
    store = InMemoryQuestionStore(_claim())
    runner = SecQuestionAssessmentRunner(store, storage=SimpleNamespace())

    first = await _run(runner, store.claim)
    second = await _run(runner, store.claim)

    assert first is second is store.completed
    assert store.failures == []


async def test_timeout_during_publication_is_retained_as_a_timeout_failure(
    monkeypatch,
):
    store = InMemoryQuestionStore(_claim())

    async def timed_out(claim):
        raise TimeoutError("Injected publication timeout")

    monkeypatch.setattr(store, "complete_empty", timed_out)

    with pytest.raises(TimeoutError, match="Injected publication timeout"):
        await _run(SecQuestionAssessmentRunner(store, SimpleNamespace()), store.claim)

    [failure] = store.failures
    assert failure.failure_type == "timeout"
    assert failure.error_type == "TimeoutError"
    assert failure.message == "Question worker failed before completing publication."
    assert failure.model_usage is None
    assert failure.provider_route == "litellm/openai"


async def test_unavailable_failure_store_is_logged_and_the_original_error_raised(
    monkeypatch, caplog
):
    store = InMemoryQuestionStore(_claim())

    async def publication_failed(claim):
        raise RuntimeError("publication failed")

    async def store_unavailable(claim, failure):
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(store, "complete_empty", publication_failed)
    monkeypatch.setattr(store, "record_failure", store_unavailable)

    with pytest.raises(RuntimeError, match="publication failed"):
        await _run(SecQuestionAssessmentRunner(store, SimpleNamespace()), store.claim)

    assert "Could not retain failure" in caplog.text
    assert "ConnectionError" in caplog.text


@pytest.mark.parametrize("lost_authority", [ClaimLostError, ResearchJobInactiveError])
async def test_rejected_publication_raises_lost_authority_from_failure_recording(
    monkeypatch, lost_authority
):
    store = InMemoryQuestionStore(_claim())

    async def rejected(claim):
        raise ValueError("Assessment differs from its accepted proposal")

    async def unauthorised(claim, failure):
        raise lost_authority("The attempt no longer owns the question")

    monkeypatch.setattr(store, "complete_empty", rejected)
    monkeypatch.setattr(store, "record_failure", unauthorised)

    with pytest.raises(lost_authority):
        await _run(SecQuestionAssessmentRunner(store, SimpleNamespace()), store.claim)


@pytest.mark.parametrize("ignores_cancellation", [False, True])
async def test_cancelled_failure_recording_stops_at_the_cleanup_deadline_when_the_store_stalls(
    monkeypatch, ignores_cancellation
):
    store = InMemoryQuestionStore(_claim())
    entered, release, store_cancelled = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def publication_failed(claim):
        raise RuntimeError("publication failed")

    async def stalled_record(claim, failure):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            store_cancelled.set()
            if not ignores_cancellation:
                raise
            await release.wait()

    monkeypatch.setattr(store, "complete_empty", publication_failed)
    monkeypatch.setattr(store, "record_failure", stalled_record)
    runner = SecQuestionAssessmentRunner(
        store, SimpleNamespace(), failure_cleanup_seconds=0.05
    )
    task = asyncio.create_task(_run(runner, store.claim))

    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done
        with pytest.raises(asyncio.CancelledError):
            task.result()
        assert store_cancelled.is_set()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancellation_during_failure_recording_outranks_a_lost_claim(
    monkeypatch,
):
    store = InMemoryQuestionStore(_claim())
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def publication_failed(claim):
        raise RuntimeError("publication failed")

    async def reclaimed_record(claim, failure):
        entered.set()
        await release.wait()
        finished.set()
        raise ClaimLostError("Another attempt owns the question")

    monkeypatch.setattr(store, "complete_empty", publication_failed)
    monkeypatch.setattr(store, "record_failure", reclaimed_record)
    task = asyncio.create_task(
        _run(SecQuestionAssessmentRunner(store, SimpleNamespace()), store.claim)
    )

    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError) as error:
            await asyncio.wait_for(task, timeout=1)
        assert not isinstance(error.value, QuestionExecutionCancelled)
        assert finished.is_set()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
