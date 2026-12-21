"""Bounded execution and durable handoff for a pinned assessment batch."""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.services.research_jobs.question_assessment.assessment_set import (
    QuestionAssessmentBatchExecutionError,
    QuestionAssessmentSetIncompleteError,
    SecQuestionAssessmentSetExecutor,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionWorkClaimedError,
)
from database.crud.question_assessment.question_assessments import (
    RecoveredAssessmentBatch,
)


RESEARCH_JOB_ID = UUID("00000000-0000-0000-0000-000000000001")
USER_ID = UUID("00000000-0000-0000-0000-000000000002")
BATCH_ID = UUID("00000000-0000-0000-0000-000000000003")


@dataclass(frozen=True)
class FakeCompleteSet:
    question_ids: tuple[str, ...]


class FakeBatchStore:
    def __init__(self, question_ids, *, concurrency=10, blocked=()):
        self.question_ids = tuple(question_ids)
        self.concurrency = concurrency
        self.blocked = set(blocked)
        self.persisted = {}
        self.completion_order = []
        self.recovery_count = 0
        self.publication_count = 0

    def complete(self, question_id):
        self.persisted[question_id] = question_id
        self.completion_order.append(question_id)

    async def recover_batch(self, research_job_id, user_id, batch_id):
        self.recovery_count += 1
        unfinished = tuple(
            SimpleNamespace(question=SimpleNamespace(question_id=question_id))
            for question_id in self.question_ids
            if question_id not in self.persisted and question_id not in self.blocked
        )
        return RecoveredAssessmentBatch(
            batch=SimpleNamespace(
                question_set=SimpleNamespace(
                    questions=tuple(
                        SimpleNamespace(question_id=question_id)
                        for question_id in self.question_ids
                    )
                ),
                configuration=SimpleNamespace(
                    execution_limits=SimpleNamespace(max_concurrency=self.concurrency)
                ),
            ),
            completed=tuple(
                SimpleNamespace(
                    execution=SimpleNamespace(
                        input=SimpleNamespace(
                            question=SimpleNamespace(question_id=question_id)
                        )
                    )
                )
                for question_id in self.question_ids
                if question_id in self.persisted
            ),
            unfinished_inputs=unfinished,
            blocked_question_ids=tuple(
                question_id
                for question_id in self.question_ids
                if question_id in self.blocked and question_id not in self.persisted
            ),
        )

    async def publish(self, research_job_id, user_id, batch_id):
        self.publication_count += 1
        if any(question_id not in self.persisted for question_id in self.question_ids):
            return None
        return FakeCompleteSet(self.question_ids)


class FakeQuestionRunner:
    def __init__(self, store):
        self.store = store
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.first_wave = asyncio.Barrier(10)
        self.first_wave_finished = asyncio.Event()
        self.failure = None
        self.settling_started = asyncio.Event()
        self.allow_settlement = asyncio.Event()
        self.barrier = None

    async def run(self, research_job_id, user_id, batch_id, question_id):
        self.calls.append(question_id)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if question_id.startswith("q") and int(question_id[1:]) < 10:
                await self.first_wave.wait()
                if question_id == "q09":
                    self.store.complete(question_id)
                    self.first_wave_finished.set()
                    return question_id
                await self.first_wave_finished.wait()

            if question_id == "fail":
                await self.settling_started.wait()
                self.allow_settlement.set()
                if self.failure is not None:
                    raise self.failure
            if question_id == "settle":
                self.settling_started.set()
                await self.allow_settlement.wait()

            if self.barrier is not None:
                await self.barrier.wait()

            self.store.complete(question_id)
            return question_id
        finally:
            self.active -= 1


def executor_for(store, runner):
    return SecQuestionAssessmentSetExecutor(batch_store=store, question_runner=runner)


async def test_executes_queued_questions_with_bounded_concurrency_and_pinned_order():
    # Ten active questions, one queued, and one previously completed result.
    question_ids = tuple(f"q{index:02}" for index in range(12))
    store = FakeBatchStore(question_ids, concurrency=12)
    store.persisted["q11"] = "q11"
    runner = FakeQuestionRunner(store)

    complete = await executor_for(store, runner).execute(
        RESEARCH_JOB_ID, USER_ID, BATCH_ID, max_concurrency=10
    )

    assert complete.question_ids == question_ids
    assert runner.max_active == 10
    assert "q00" in runner.calls
    assert "q10" in runner.calls
    assert "q11" not in runner.calls
    assert store.completion_order[0] == "q09"
    assert store.persisted["q09"] == "q09"
    assert store.publication_count == 1


async def test_saved_concurrency_limit_caps_the_requested_application_limit():
    question_ids = tuple(f"worker-{index}" for index in range(8))
    store = FakeBatchStore(question_ids, concurrency=2)
    runner = FakeQuestionRunner(store)
    runner.barrier = asyncio.Barrier(2)

    complete = await executor_for(store, runner).execute(
        RESEARCH_JOB_ID, USER_ID, BATCH_ID, max_concurrency=10
    )

    assert complete.question_ids == question_ids
    assert runner.max_active == 2


async def test_failure_stops_new_work_and_settles_inflight_results_for_recovery():
    store = FakeBatchStore(("fail", "settle", "never"), concurrency=2)
    runner = FakeQuestionRunner(store)
    runner.failure = RuntimeError("model failed")
    executor = executor_for(store, runner)

    with pytest.raises(QuestionAssessmentBatchExecutionError) as error:
        await executor.execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID)

    assert error.value.question_id == "fail"
    assert isinstance(error.value.__cause__, RuntimeError)
    assert store.persisted == {"settle": "settle"}
    assert runner.calls == ["fail", "settle"]
    assert store.publication_count == 0

    runner.failure = None
    complete = await executor.execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID)

    assert complete.question_ids == ("fail", "settle", "never")
    assert runner.calls.count("settle") == 1
    assert store.persisted == {
        "fail": "fail",
        "settle": "settle",
        "never": "never",
    }


async def test_batch_budget_exhaustion_preserves_inflight_success_and_pending_questions():
    store = FakeBatchStore(("budget", "settle", "never"), concurrency=2)

    class BudgetOverrun(RuntimeError):
        failure_type = "budget_exhausted"
        reason = "Provider-reported usage crossed the pinned batch token budget."

    class BudgetRunner:
        def __init__(self):
            self.calls = []
            self.settle_started = asyncio.Event()
            self.allow_settlement = asyncio.Event()
            self.failure_reported = asyncio.Event()
            self.allow_retry = False

        async def run(self, research_job_id, user_id, batch_id, question_id):
            self.calls.append(question_id)
            if question_id == "budget" and not self.allow_retry:
                await self.settle_started.wait()
                store.complete(question_id)
                self.failure_reported.set()
                raise BudgetOverrun(BudgetOverrun.reason)
            if question_id == "settle":
                self.settle_started.set()
                await self.allow_settlement.wait()
            store.complete(question_id)
            return question_id

    runner = BudgetRunner()
    executor = executor_for(store, runner)
    pending = asyncio.create_task(executor.execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID))
    await runner.failure_reported.wait()
    runner.allow_settlement.set()

    with pytest.raises(QuestionAssessmentBatchExecutionError) as error:
        await pending

    assert error.value.question_id == "budget"
    assert error.value.failure_type == "budget_exhausted"
    assert "token budget" in error.value.reason
    assert store.persisted == {"budget": "budget", "settle": "settle"}
    assert runner.calls == ["budget", "settle"]
    assert store.publication_count == 0

    runner.allow_retry = True
    complete = await executor.execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID)

    assert complete.question_ids == ("budget", "settle", "never")
    assert runner.calls.count("budget") == 1
    assert runner.calls.count("settle") == 1
    assert store.persisted == {
        "budget": "budget",
        "settle": "settle",
        "never": "never",
    }


async def test_live_claims_keep_the_batch_incomplete_without_returning_a_partial_set():
    store = FakeBatchStore(("owned", "open"), blocked=("owned",))
    runner = FakeQuestionRunner(store)

    with pytest.raises(QuestionAssessmentSetIncompleteError) as error:
        await executor_for(store, runner).execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID)

    assert error.value.question_ids == ("owned",)
    assert runner.calls == ["open"]
    assert store.publication_count == 1


async def test_claim_race_is_rechecked_and_never_reported_as_complete():
    store = FakeBatchStore(("raced",), concurrency=1)

    class ClaimRaceRunner:
        async def run(self, research_job_id, user_id, batch_id, question_id):
            raise QuestionWorkClaimedError("another worker owns this question")

    with pytest.raises(QuestionAssessmentSetIncompleteError) as error:
        await executor_for(store, ClaimRaceRunner()).execute(
            RESEARCH_JOB_ID, USER_ID, BATCH_ID
        )

    assert error.value.question_ids == ("raced",)
    assert store.recovery_count == 2


async def test_publication_retries_if_another_worker_finishes_during_recovery():
    class FinishingWorkerStore(FakeBatchStore):
        async def recover_batch(self, research_job_id, user_id, batch_id):
            if self.recovery_count == 1:
                self.blocked.clear()
                self.complete("owned")
            return await super().recover_batch(research_job_id, user_id, batch_id)

        async def publish(self, research_job_id, user_id, batch_id):
            self.publication_count += 1
            if self.publication_count == 1:
                return None
            if all(question_id in self.persisted for question_id in self.question_ids):
                return FakeCompleteSet(self.question_ids)
            return None

    store = FinishingWorkerStore(("owned",), blocked=("owned",))

    complete = await executor_for(store, FakeQuestionRunner(store)).execute(
        RESEARCH_JOB_ID, USER_ID, BATCH_ID
    )

    assert complete.question_ids == ("owned",)
    assert store.recovery_count == 2
    assert store.publication_count == 2


async def test_cancellation_waits_for_worker_cleanup_and_does_not_publish():
    store = FakeBatchStore(tuple(f"question-{index}" for index in range(12)))

    class BlockingRunner:
        def __init__(self):
            self.started = asyncio.Event()
            self.cleanup_finished = asyncio.Event()

        async def run(self, research_job_id, user_id, batch_id, question_id):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cleanup_finished.set()
                raise

    runner = BlockingRunner()
    task = asyncio.create_task(
        executor_for(store, runner).execute(RESEARCH_JOB_ID, USER_ID, BATCH_ID)
    )
    await runner.started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert runner.cleanup_finished.is_set()
    assert store.publication_count == 0
