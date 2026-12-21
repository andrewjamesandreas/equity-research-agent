# ruff: noqa: F811 - imported publication fixture is consumed by pytest

"""Memo workflow from startup through real publications and fake provider/model I/O."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.external_apis.adapters.fmp import FMPProvider
from app.domain.financial_acquisitions import FinancialAcquisitionPolicy
from app.services.research_jobs import pipeline
from app.services.research_jobs.sec_evidence import packets
from app.services.research_jobs.financial_evidence.acquisition_sync import (
    FinancialAcquisitionSynchronizer,
)
from app.services.research_jobs.financial_evidence import preparation
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
)
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    ResearchJobWorkflowVersion,
    Status,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
)
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.research_memo.memo_interruptions import (
    MemoInterruptionRepository,
)
from test_financial_preparation import response_for
from app.services.research_jobs.research_memo import delivery
from test_research_job_sec_evidence import configured_pipeline as configured_pipeline
from database.crud.financial.acquisitions import FinancialAcquisitionRepository
from database.crud.financial.analysis_sets import FinancialAnalysisSetRepository


pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


@pytest.fixture
def pipeline_workflow_version(request):
    return getattr(request, "param", ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2)


@pytest.fixture
async def isolated_pipeline_sessions(get_session):
    return async_sessionmaker(get_session.bind.engine, expire_on_commit=False)


@pytest.fixture
async def financial_pipeline(configured_pipeline, monkeypatch):
    context = configured_pipeline
    context.requests = []
    context.financial_started.clear()
    context.financial_finished.clear()
    context.respond = response_for

    async def respond(request):
        context.requests.append(request)
        context.financial_started.set()
        await context.financial_release.wait()
        result = context.respond(request)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        @asynccontextmanager
        async def providers():
            yield FMPProvider(apikey="test", client=client)

        job_locks = {}
        redis = SimpleNamespace(
            lock=lambda key, **kwargs: job_locks.setdefault(key, asyncio.Lock())
        )
        monkeypatch.setattr(preparation, "redis_client", lambda: redis)
        locks = {}

        @asynccontextmanager
        async def lock_category(key):
            async with locks.setdefault(key, asyncio.Lock()):
                yield

        sync = FinancialAcquisitionSynchronizer(
            session_factory=context.factory,
            provider_session=providers,
            lock_factory=lock_category,
            now=lambda: datetime.now(timezone.utc),
        )
        monkeypatch.setattr(
            FinancialAcquisitionSynchronizer, "from_runtime", lambda *args: sync
        )
        # Retain real acquisition policy selection, without waiting for transient
        # HTTP retries in the failure scenarios.
        context.policy = FinancialAcquisitionPolicy(max_provider_retries=0)
        async with context.factory() as session, session.begin():
            await FinancialAcquisitionRepository(session).pin_policy(
                context.job_id, context.user_id, context.policy
            )
        context.financial_published = asyncio.Event()
        publish = preparation.publish_or_recover_analysis_set

        async def observed_publication(*args, **kwargs):
            result = await publish(*args, **kwargs)
            context.financial_published.set()
            return result

        monkeypatch.setattr(
            preparation, "publish_or_recover_analysis_set", observed_publication
        )

        yield context


async def read_job(context):
    async with context.factory() as session:
        return await ResearchJobRepository(session).get_by_id_private(
            context.job_id, context.user_id
        )


# Keep the complete Question Set at this publication/concurrency boundary.
# Lifecycle cases below select one annual question unless both filing forms matter.
@pytest.mark.parametrize("configured_pipeline", [{"questions": "broad"}], indirect=True)
async def test_financial_pipeline_waits_for_both_publications_and_completes_without_graph(
    financial_pipeline, monkeypatch
):
    context = financial_pipeline
    context.financial_release.clear()
    context.assessment_release.clear()
    task = asyncio.create_task(pipeline.run_full_pipeline(context.job_id))
    try:
        await asyncio.wait_for(context.financial_started.wait(), 30)
        await asyncio.wait_for(context.assessment_started.wait(), 30)
        assert not context.memo_started.is_set()
        context.assessment_release.set()
        await context.assessment_queue.get()
        assert not context.memo_started.is_set()
        context.financial_release.set()
        await asyncio.wait_for(task, 60)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    job = await read_job(context)
    assert job.status == Status.COMPLETED
    assert job.graph_started_at is None
    async with context.factory() as session:
        financial = await FinancialAnalysisSetRepository(session).get_for_research_job(
            context.job_id, context.user_id
        )
    assert financial is not None
    assert len(context.memo_calls) == 1
    before = len(context.requests)
    await pipeline.run_full_pipeline(context.job_id)
    assert len(context.requests) == before
    assert len(context.memo_calls) == 1


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_cancellation_after_financial_publication_recovers_without_acquisition(
    financial_pipeline,
):
    context = financial_pipeline
    context.assessment_release.clear()
    task = asyncio.create_task(pipeline.run_full_pipeline(context.job_id))
    try:
        await asyncio.wait_for(context.financial_published.wait(), 30)
        await asyncio.wait_for(context.assessment_started.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (await read_job(context)).status == Status.RUNNING
    assert not context.memo_calls
    before = len(context.requests)
    context.assessment_release.set()
    await pipeline.run_full_pipeline(context.job_id)
    assert (await read_job(context)).status == Status.COMPLETED
    assert len(context.requests) == before
    assert len(context.memo_calls) == 1


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_exhausted_memo_failure_fails_job_and_redelivery_does_not_regenerate(
    financial_pipeline,
):
    context = financial_pipeline
    context.memo_failure = True
    await pipeline.run_full_pipeline(context.job_id)
    job = await read_job(context)
    assert job.status == Status.FAILED
    assert job.failure_cause == ResearchJobFailureCause.MEMO_FAILED
    assert len(context.memo_calls) == 1
    before = len(context.requests)
    await pipeline.run_full_pipeline(context.job_id)
    assert len(context.requests) == before
    assert len(context.memo_calls) == 1


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
@pytest.mark.parametrize(
    ("failing_branch", "error", "sec_status", "cause"),
    [
        (
            "sec",
            "Selected Filing Set is empty",
            SecFilingProcessingJobStatus.COMPLETED,
            ResearchJobFailureCause.SEC_PREPARATION_FAILED,
        ),
        (
            "financial",
            "FMP integrity error",
            SecFilingProcessingJobStatus.FAILED,
            ResearchJobFailureCause.PREPARATION_FAILED,
        ),
    ],
)
async def test_failed_sec_scope_prevents_writer_with_cause_of_raised_error(
    financial_pipeline, monkeypatch, failing_branch, error, sec_status, cause
):
    from app.services.documents.sec_edgar import processing

    context = financial_pipeline

    class EmptyAcquisition:
        async def select(self):
            if failing_branch == "financial":
                raise RuntimeError("EDGAR selection failed")
            return []

        async def retrieve_documents(self, selections):
            return []

    monkeypatch.setattr(
        processing, "SECEdgarAcquisition", lambda *args: EmptyAcquisition()
    )
    if failing_branch == "financial":
        # The SEC Filing Processing Job fails, but its branch stays pending, so
        # the financial error is the one that fails preparation.
        sec_failed = asyncio.Event()
        prepare_sec_evidence = packets.prepare_sec_evidence

        async def pending_after_sec_failure(*args, **kwargs):
            try:
                await prepare_sec_evidence(*args, **kwargs)
            except Exception:
                sec_failed.set()
                await asyncio.Event().wait()

        async def fail_financial_after_sec(*args, **kwargs):
            await sec_failed.wait()
            raise ValueError(error)

        monkeypatch.setattr(packets, "prepare_sec_evidence", pending_after_sec_failure)
        monkeypatch.setattr(
            preparation, "prepare_financial_evidence", fail_financial_after_sec
        )

    with pytest.raises((RuntimeError, ValueError), match=error):
        await asyncio.wait_for(pipeline.run_full_pipeline(context.job_id), 60)

    job = await read_job(context)
    async with context.factory() as session:
        processing_job = await session.get(
            SecFilingProcessingJob, job.sec_filing_processing_job_id
        )
    assert processing_job.status == sec_status
    assert job.status == Status.FAILED
    assert job.failure_cause == cause
    assert error in job.failure_detail
    assert not context.memo_calls


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_cancelled_writer_resumes_from_saved_pins_after_owner_request(
    financial_pipeline, monkeypatch
):
    context = financial_pipeline
    context.memo_release.clear()
    task = asyncio.create_task(pipeline.run_full_pipeline(context.job_id))
    try:
        await asyncio.wait_for(context.memo_started.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (await read_job(context)).status == Status.RUNNING
    before = len(context.requests)

    def unavailable_defaults(writer):
        raise AssertionError(f"Recovery must not read current {writer} writer defaults")

    monkeypatch.setattr(delivery, "new_run_configuration", unavailable_defaults)
    context.memo_release.set()
    # Redelivery leaves the interrupted memo for the owner's resume request.
    await pipeline.run_full_pipeline(context.job_id)
    assert (await read_job(context)).status == Status.RUNNING
    async with context.factory() as session, session.begin():
        token = await MemoInterruptionRepository(session).reserve(
            context.job_id, context.user_id
        )
    await delivery.resume(context.job_id, token, session_factory=context.factory)
    assert (await read_job(context)).status == Status.COMPLETED
    assert len(context.requests) == before
    assert len(context.memo_calls) == 2


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_old_preparation_failure_cannot_fail_newer_memo_owner(
    financial_pipeline, monkeypatch
):
    context = financial_pipeline
    original = preparation.prepare_financial_evidence
    older_started, release_older = asyncio.Event(), asyncio.Event()
    first = True

    async def delayed_preparation(job_id, user_id, **kwargs):
        nonlocal first
        if first:
            first = False
            older_started.set()
            await release_older.wait()
            raise TimeoutError("Older delivery lost preparation transport")
        return await original(job_id, user_id, **kwargs)

    monkeypatch.setattr(preparation, "prepare_financial_evidence", delayed_preparation)
    context.memo_release.clear()
    older = asyncio.create_task(pipeline.run_full_pipeline(context.job_id))
    await asyncio.wait_for(older_started.wait(), 30)
    newer = asyncio.create_task(pipeline.run_full_pipeline(context.job_id))
    try:
        await asyncio.wait_for(context.memo_started.wait(), 30)
        release_older.set()
        with pytest.raises(TimeoutError, match="Older delivery"):
            await older
        assert (await read_job(context)).status == Status.RUNNING
        context.memo_release.set()
        await asyncio.wait_for(newer, 30)
    finally:
        for task in (older, newer):
            task.cancel()
        await asyncio.gather(older, newer, return_exceptions=True)
    assert (await read_job(context)).status == Status.COMPLETED
    assert len(context.memo_calls) == 1


@pytest.fixture
async def startup_job(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    sec_retrieval_configuration: SecRetrievalConfiguration,
    pipeline_workflow_version: ResearchJobWorkflowVersion,
) -> ResearchJob:
    user_id = uuid4()
    async with isolated_pipeline_sessions() as session, session.begin():
        session.add(
            UserTable(
                id=user_id,
                username=f"startup-{user_id.hex[:12]}",
                email=f"startup-{user_id.hex[:12]}@example.com",
                hashed_password="hash",
            )
        )
        await session.flush()
        configuration = await SecRetrievalConfigurationRepository(session).register(
            sec_retrieval_configuration, owner_user_id=None
        )
        job = ResearchJob(
            id=uuid4(),
            user_id=user_id,
            ticker="AAPL",
            status=Status.PENDING,
            workflow_version=pipeline_workflow_version,
            sec_retrieval_configuration_id=configuration.id,
        )
        await ResearchJobRepository(session).create(job)
    return job


@pytest.mark.parametrize("status", [Status.PENDING, Status.RUNNING])
@pytest.mark.parametrize("expire_on_commit", [False, True])
async def test_start_commits_running_job_and_returns_execution_context(
    get_session: AsyncSession,
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    startup_job: ResearchJob,
    status: Status,
    expire_on_commit: bool,
) -> None:
    async with isolated_pipeline_sessions() as session, session.begin():
        (await session.get(ResearchJob, startup_job.id)).status = status

    context = await pipeline.start_research_job(
        startup_job.id,
        session_factory=async_sessionmaker(
            get_session.bind.engine, expire_on_commit=expire_on_commit
        ),
    )

    assert context == pipeline.ResearchJobExecutionContext(
        ticker="AAPL", user_id=startup_job.user_id
    )
    async with isolated_pipeline_sessions() as observer:
        persisted = await ResearchJobRepository(observer).get_by_id_internal(
            startup_job.id
        )
        assert persisted is not None and persisted.status == Status.RUNNING


@pytest.mark.parametrize(
    ("pinned", "reason"),
    [
        ({}, "no pinned SEC retrieval configuration"),
        (
            {"required_parser_version": "linked-quarterly/v26"},
            "SEC parser linked-quarterly/v26 is retired; submit a new job",
        ),
    ],
)
@pytest.mark.parametrize("status", [Status.PENDING, Status.RUNNING])
async def test_unconfigured_or_retired_parser_job_fails_durably_before_start(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    startup_job: ResearchJob,
    status: Status,
    pinned: dict[str, str],
    reason: str,
) -> None:
    legacy_job_id = uuid4()
    if pinned:
        pinned = {
            **pinned,
            "sec_retrieval_configuration_id": startup_job.sec_retrieval_configuration_id,
        }
        if status == Status.RUNNING:
            # A running job records the parser its earlier worker claimed with.
            pinned["worker_parser_version"] = pinned["required_parser_version"]
    async with isolated_pipeline_sessions() as session, session.begin():
        await ResearchJobRepository(session).create(
            ResearchJob(
                id=legacy_job_id,
                user_id=startup_job.user_id,
                ticker="AAPL",
                status=status,
                workflow_version=ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2,
                **pinned,
            )
        )

    with pytest.raises(ValueError, match=reason):
        await pipeline.start_research_job(
            legacy_job_id, session_factory=isolated_pipeline_sessions
        )

    async with isolated_pipeline_sessions() as observer:
        persisted = await ResearchJobRepository(observer).get_by_id_internal(
            legacy_job_id
        )
        assert persisted is not None and persisted.status == Status.FAILED
        assert persisted.failure_cause == ResearchJobFailureCause.UNSUPPORTED_LEGACY_JOB
        assert reason in persisted.failure_detail
        assert persisted.graph_started_at is None


@pytest.mark.parametrize("status", [Status.FAILED, Status.COMPLETED])
async def test_terminal_legacy_job_is_skipped_before_configuration_validation(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    startup_job: ResearchJob,
    status: Status,
) -> None:
    legacy_job_id = uuid4()
    async with isolated_pipeline_sessions() as session, session.begin():
        await ResearchJobRepository(session).create(
            ResearchJob(
                id=legacy_job_id,
                user_id=startup_job.user_id,
                ticker="AAPL",
                status=status,
                workflow_version=ResearchJobWorkflowVersion.LEGACY_GRAPH_V1,
            )
        )

    assert (
        await pipeline.start_research_job(
            legacy_job_id, session_factory=isolated_pipeline_sessions
        )
        is None
    )

    async with isolated_pipeline_sessions() as observer:
        persisted = await ResearchJobRepository(observer).get_by_id_internal(
            legacy_job_id
        )
        assert persisted is not None and persisted.status == status


async def test_missing_job_is_safe_to_start(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
) -> None:
    assert (
        await pipeline.start_research_job(
            uuid4(), session_factory=isolated_pipeline_sessions
        )
        is None
    )


@pytest.mark.parametrize("status", [Status.FAILED, Status.COMPLETED])
async def test_concurrent_terminal_transition_prevents_startup(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    startup_job: ResearchJob,
    status: Status,
) -> None:
    job_loaded = asyncio.Event()

    def observed_factory() -> AsyncSession:
        session = isolated_pipeline_sessions()
        event.listen(
            session.sync_session, "loaded_as_persistent", lambda *_: job_loaded.set()
        )
        return session

    async with asyncio.TaskGroup() as tasks:
        async with (
            isolated_pipeline_sessions() as competing_session,
            competing_session.begin(),
        ):
            # Hold the row lock while startup reads the old, nonterminal status.
            locked = await competing_session.get(
                ResearchJob, startup_job.id, with_for_update=True
            )
            startup = tasks.create_task(
                pipeline.start_research_job(
                    startup_job.id, session_factory=observed_factory
                )
            )
            await asyncio.wait_for(job_loaded.wait(), timeout=5)
            locked.status = status

        assert await asyncio.wait_for(startup, timeout=5) is None

    async with isolated_pipeline_sessions() as observer:
        persisted = await ResearchJobRepository(observer).get_by_id_internal(
            startup_job.id
        )
        assert persisted is not None and persisted.status == status


async def test_failed_commit_rolls_back_startup(
    isolated_pipeline_sessions: async_sessionmaker[AsyncSession],
    startup_job: ResearchJob,
) -> None:
    def reject_commit(_session: Session) -> None:
        raise ConnectionError("database is unavailable")

    def failing_factory() -> AsyncSession:
        session = isolated_pipeline_sessions()
        event.listen(session.sync_session, "before_commit", reject_commit)
        return session

    with pytest.raises(ConnectionError, match="database is unavailable"):
        await pipeline.start_research_job(
            startup_job.id, session_factory=failing_factory
        )

    async with isolated_pipeline_sessions() as observer:
        persisted = await ResearchJobRepository(observer).get_by_id_internal(
            startup_job.id
        )
        assert persisted is not None and persisted.status == Status.PENDING


@pytest.mark.parametrize(
    "pipeline_workflow_version",
    [
        ResearchJobWorkflowVersion.LEGACY_GRAPH_V1,
        ResearchJobWorkflowVersion.FINANCIAL_MEMO_V1,
    ],
    indirect=True,
)
async def test_worker_rejects_unfinished_non_v2_workflow_without_conversion(
    isolated_pipeline_sessions, startup_job, pipeline_workflow_version, monkeypatch
):
    monkeypatch.setattr(pipeline, "async_session_factory", isolated_pipeline_sessions)
    with pytest.raises(
        ValueError, match="unfinished legacy jobs require explicit migration"
    ):
        await pipeline.run_full_pipeline(startup_job.id)
    async with isolated_pipeline_sessions() as session:
        saved = await ResearchJobRepository(session).get_by_id_internal(startup_job.id)
        assert saved.status == Status.FAILED
        assert saved.failure_cause == ResearchJobFailureCause.UNSUPPORTED_LEGACY_JOB
        assert saved.workflow_version == pipeline_workflow_version
        assert saved.graph_started_at is None
