"""The ResearchJob transition table, exercised through `ResearchJobLifecycle`."""

from collections.abc import Awaitable, Callable
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    ResearchJobWorkflowVersion,
    Status,
)
from database.crud.research_jobs.lifecycle import (
    ResearchJobLifecycle,
    saved_failure_detail,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
    UnsearchableFilingCause,
)
from database.research_memo.models import ResearchMemoInterruption

Transition = Callable[[ResearchJobLifecycle, ResearchJob], Awaitable[bool]]

_ERROR = RuntimeError("preparation stopped")

_GUARDED_TRANSITIONS: dict[
    str, tuple[Transition, Status, ResearchJobFailureCause | None]
] = {
    "start": (
        lambda lifecycle, job: lifecycle.start(job.id, worker_parser=None),
        Status.RUNNING,
        None,
    ),
    "fail_unsupported_workflow": (
        lambda lifecycle, job: lifecycle.fail_unsupported_workflow(job.id, "retired"),
        Status.FAILED,
        ResearchJobFailureCause.UNSUPPORTED_LEGACY_JOB,
    ),
    "fail_dispatch": (
        lambda lifecycle, job: lifecycle.fail_dispatch(job.id, _ERROR),
        Status.FAILED,
        ResearchJobFailureCause.DISPATCH_FAILED,
    ),
    "conclude_insufficient_evidence": (
        lambda lifecycle, job: lifecycle.conclude_insufficient_evidence(
            job.id, job.user_id
        ),
        Status.INSUFFICIENT_EVIDENCE,
        None,
    ),
    "fail_preparation": (
        lambda lifecycle, job: lifecycle.fail_preparation(job.id, _ERROR),
        Status.FAILED,
        ResearchJobFailureCause.PREPARATION_FAILED,
    ),
    "fail_sec_preparation": (
        lambda lifecycle, job: lifecycle.fail_sec_preparation(job.id, _ERROR),
        Status.FAILED,
        ResearchJobFailureCause.PREPARATION_FAILED,
    ),
}
"""Transitions that report whether they changed the job: (call, target, cause)."""


async def _complete_memo(lifecycle: ResearchJobLifecycle, job: ResearchJob) -> bool:
    await lifecycle.complete_memo(job.id)
    return True


async def _fail_memo(lifecycle: ResearchJobLifecycle, job: ResearchJob) -> bool:
    await lifecycle.fail_memo(job.id, "Memo run exhausted")
    return True


_MEMO_TRANSITIONS: dict[
    str, tuple[Transition, Status, ResearchJobFailureCause | None]
] = {
    "complete_memo": (_complete_memo, Status.COMPLETED, None),
    "fail_memo": (_fail_memo, Status.FAILED, ResearchJobFailureCause.MEMO_FAILED),
}
"""Transitions under a memo claim, which require an active job."""


@pytest.fixture
def make_job(get_session: AsyncSession) -> Callable[[Status], Awaitable[ResearchJob]]:
    async def make(status: Status) -> ResearchJob:
        user_id = uuid4()
        get_session.add(
            UserTable(
                id=user_id,
                username=f"lifecycle-{user_id.hex[:12]}",
                email=f"lifecycle-{user_id.hex[:12]}@example.com",
                hashed_password="hash",
            )
        )
        job = ResearchJob(
            user_id=user_id,
            ticker="AAPL",
            status=status,
            workflow_version=ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2,
        )
        get_session.add(job)
        await get_session.flush()
        return job

    return make


async def _record_interruption(session: AsyncSession, job: ResearchJob) -> None:
    """Save recovery state without building the evidence its foreign keys name."""
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    session.add(
        ResearchMemoInterruption(
            research_job_id=job.id,
            assessment_set_id=uuid4(),
            financial_unavailability_job_id=job.id,
            reason="memo_start_failed",
        )
    )
    await session.flush()
    await session.execute(text("SET LOCAL session_replication_role = origin"))


@pytest.mark.parametrize("name", list(_GUARDED_TRANSITIONS))
@pytest.mark.parametrize("status", list(Status))
async def test_transition_moves_only_an_active_job_to_its_target(
    get_session: AsyncSession, make_job, name: str, status: Status
) -> None:
    transition, target, cause = _GUARDED_TRANSITIONS[name]
    job = await make_job(status)
    active = status in Status.ACTIVE

    changed = await transition(ResearchJobLifecycle(get_session), job)
    await get_session.refresh(job)

    assert changed is active
    assert job.status == (target if active else status)
    assert job.failure_cause == (cause if active else None)


@pytest.mark.parametrize("name", list(_MEMO_TRANSITIONS))
@pytest.mark.parametrize("status", list(Status))
async def test_memo_transition_concludes_an_active_job_and_rejects_a_terminal_one(
    get_session: AsyncSession, make_job, name: str, status: Status
) -> None:
    transition, target, cause = _MEMO_TRANSITIONS[name]
    job = await make_job(status)
    lifecycle = ResearchJobLifecycle(get_session)

    if status in Status.TERMINAL:
        with pytest.raises(ValueError, match="is not active"):
            await transition(lifecycle, job)
        return
    await transition(lifecycle, job)
    await get_session.refresh(job)

    assert (job.status, job.failure_cause) == (target, cause)


@pytest.mark.parametrize(
    "name",
    ["fail_unsupported_workflow", "fail_dispatch", "complete_memo", "fail_memo"],
)
async def test_concluding_transition_removes_memo_interruption_recovery_state(
    get_session: AsyncSession, make_job, name: str
) -> None:
    transition, target, _ = {**_GUARDED_TRANSITIONS, **_MEMO_TRANSITIONS}[name]
    job = await make_job(Status.RUNNING)
    await _record_interruption(get_session, job)

    await transition(ResearchJobLifecycle(get_session), job)
    await get_session.refresh(job)

    assert job.status == target
    assert await get_session.get(ResearchMemoInterruption, job.id) is None


@pytest.mark.parametrize(
    "name",
    [
        "start",
        "conclude_insufficient_evidence",
        "fail_preparation",
        "fail_sec_preparation",
    ],
)
async def test_interrupted_job_stays_with_its_memo_only_delivery(
    get_session: AsyncSession, make_job, name: str
) -> None:
    transition, _, _ = _GUARDED_TRANSITIONS[name]
    job = await make_job(Status.RUNNING)
    await _record_interruption(get_session, job)

    changed = await transition(ResearchJobLifecycle(get_session), job)
    await get_session.refresh(job)

    assert changed is False
    assert job.status == Status.RUNNING
    assert await get_session.get(ResearchMemoInterruption, job.id) is not None


@pytest.mark.parametrize(
    ("sec_job_state", "cause"),
    [
        (
            {
                "unsearchable_cause": UnsearchableFilingCause.SEC_UNAVAILABLE,
                "unsearchable_accession": "0000320193-24-000123",
            },
            ResearchJobFailureCause.SEC_UNAVAILABLE,
        ),
        (
            {"unsearchable_accession": "0000320193-24-000123"},
            ResearchJobFailureCause.SEC_FILING_UNSEARCHABLE,
        ),
        (
            {"status": SecFilingProcessingJobStatus.FAILED},
            ResearchJobFailureCause.SEC_PREPARATION_FAILED,
        ),
        (
            {
                "status": SecFilingProcessingJobStatus.COMPLETED,
                "selected_document_count": 0,
            },
            ResearchJobFailureCause.SEC_PREPARATION_FAILED,
        ),
        (
            {
                "status": SecFilingProcessingJobStatus.COMPLETED,
                "selected_document_count": 2,
            },
            ResearchJobFailureCause.PREPARATION_FAILED,
        ),
    ],
)
async def test_sec_preparation_failure_takes_its_cause_from_the_jobs_own_sec_job(
    get_session: AsyncSession, make_job, sec_job_state: dict, cause
) -> None:
    job = await make_job(Status.RUNNING)
    sec_job = SecFilingProcessingJob(
        ticker="AAPL",
        user_id=job.user_id,
        research_job_id=job.id,
        filing_selection_policy={"forms": ["10-K"]},
        chunking_policy={"policy_id": "document", "version": "1"},
        embedding_policy={"policy_id": "embedding", "version": "1"},
        **{"status": SecFilingProcessingJobStatus.FAILED, **sec_job_state},
    )
    get_session.add(sec_job)
    await get_session.flush()
    job.sec_filing_processing_job_id = sec_job.id
    await get_session.flush()

    changed = await ResearchJobLifecycle(get_session).fail_sec_preparation(
        job.id, _ERROR
    )
    await get_session.refresh(job)

    assert changed is True
    assert job.failure_cause == cause


async def test_failure_detail_containing_nul_still_fails_the_job_with_its_cause(
    get_session: AsyncSession, make_job
) -> None:
    job = await make_job(Status.RUNNING)

    await ResearchJobLifecycle(get_session).fail_preparation(
        job.id, ValueError("filing text\x00 ended early")
    )
    await get_session.refresh(job)

    assert job.status == Status.FAILED
    assert job.failure_cause == ResearchJobFailureCause.PREPARATION_FAILED
    assert job.failure_detail == "ValueError: filing text ended early"


def test_failure_detail_from_a_provider_http_error_omits_the_api_key() -> None:
    request = httpx.Request(
        "GET",
        "https://financialmodelingprep.com/stable/quote?symbol=AAPL&apikey=SECRET",
    )
    with pytest.raises(httpx.HTTPStatusError) as raised:
        httpx.Response(403, request=request).raise_for_status()
    error = raised.value

    detail = saved_failure_detail(
        ResearchJobFailureCause.PREPARATION_FAILED, f"{type(error).__name__}: {error}"
    )

    assert "SECRET" not in detail
    assert "quote?symbol=AAPL&apikey=[REDACTED]'" in detail
