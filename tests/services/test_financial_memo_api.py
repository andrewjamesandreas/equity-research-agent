# ruff: noqa: F811 - imported pipeline fixtures are consumed by pytest

"""Memo submissions through HTTP, real worker entrypoint and saved owned reads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import httpx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.endpoints.research_jobs import router
from app.api.auth import get_current_user
from app.api.dependencies import get_object_storage
from app.services.research_jobs import pipeline
from app.task_queue.worker import run_analysis_task
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    ResearchJobWorkflowVersion,
)
from database.crud.research_jobs.lifecycle import ResearchJobLifecycle
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.research_memo.memo_interruptions import (
    InterruptionReason,
    MemoInterruptionRepository,
)
from database.session import get_db
from test_financial_preparation import response_for
from test_financial_memo_pipeline import (
    configured_pipeline as configured_pipeline,
    financial_pipeline as financial_pipeline,
    isolated_pipeline_sessions as isolated_pipeline_sessions,
    pipeline_workflow_version as pipeline_workflow_version,
)


pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


@pytest.fixture
async def memo_api(financial_pipeline, monkeypatch):
    context = financial_pipeline
    app = FastAPI()
    app.include_router(router)
    async with context.factory() as session:
        user = await session.get(UserTable, context.user_id)
        user.is_trial = False
        await session.commit()

    async def request_session():
        async with context.factory() as session:
            yield session

    app.dependency_overrides[get_db] = request_session
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_object_storage] = lambda: context.storage
    context.queue_mode = "execute"

    class QueuedTask:
        async def wait_result(self, *, timeout):
            if context.queue_mode == "still_running":
                # Another delivery owns the work; this wait ends without output.
                await pipeline.start_research_job(
                    context.job_id, session_factory=context.factory
                )
                return SimpleNamespace(is_err=False)
            # Taskiq records worker exceptions in its result instead of raising
            # them in the API. The API must read the durable job outcome.
            try:
                await run_analysis_task(context.job_id)
            except Exception as error:
                return SimpleNamespace(is_err=True, error=error)
            return SimpleNamespace(is_err=False)

    async def dispatch(job_id):
        async with context.factory() as session:
            saved = await ResearchJobRepository(session).get_by_id_private(
                job_id, context.user_id
            )
            assert (
                saved.workflow_version == ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2
            )
            assert saved.sec_retrieval_configuration_id is not None
        context.job_id = job_id
        return QueuedTask()

    monkeypatch.setattr(run_analysis_task, "kiq", dispatch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield context, client


@pytest.mark.parametrize("configured_pipeline", [{"questions": "mixed"}], indirect=True)
async def test_analyze_wait_returns_saved_financial_only_memo_with_period_disclosure(
    memo_api,
):
    context, client = memo_api
    submitted = await client.post("/analyze?wait=true", data={"ticker": "aapl"})
    assert submitted.status_code == 200
    body = submitted.json()
    assert body["research_job_id"] == str(context.job_id)
    opening = body["research_memo"].split("\n\n", 1)[0]
    assert "Q1 2026" in opening
    assert "Analysis of the filings produced no citable evidence." in opening
    assert body["cited_passages"] == []
    assert body["financial_analysis"]["research_job_id"] == str(context.job_id)
    assert "cited_financial_evidence" in body
    saved = await client.get(f"/research-jobs/{context.job_id}/memo")
    assert saved.status_code == 200
    assert body == saved.json()
    jobs = await client.get("/research-jobs")
    current = next(
        item for item in jobs.json() if item["research_job_id"] == str(context.job_id)
    )
    assert current["status"] == "completed"
    assert len(context.memo_calls) == 1


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_analyze_wait_returns_durable_failed_job_without_decision_message(
    memo_api, monkeypatch
):
    context, client = memo_api
    monkeypatch.setattr(
        pipeline,
        "prepare_sec_research",
        AsyncMock(side_effect=RuntimeError("SEC preparation failed")),
    )
    response = await client.post("/analyze?wait=true", data={"ticker": "aapl"})
    assert response.status_code == 200
    assert response.json() == {
        "research_job_id": str(context.job_id),
        "ticker": "AAPL",
        "status": "failed",
        "message": "Research job failed.",
    }
    jobs = await client.get("/research-jobs")
    job = next(
        item for item in jobs.json() if item["research_job_id"] == str(context.job_id)
    )
    assert job["status"] == "failed"
    saved = await client.get(f"/research-jobs/{context.job_id}/memo")
    assert saved.status_code == 404
    async with context.factory() as session:
        failed = await session.get(ResearchJob, context.job_id)
    assert failed.failure_cause == ResearchJobFailureCause.PREPARATION_FAILED
    assert failed.failure_detail == "RuntimeError: SEC preparation failed"


@pytest.mark.parametrize(
    "configured_pipeline",
    [{"questions": "empty"}],
    indirect=True,
)
async def test_analyze_wait_and_history_report_durable_insufficient_evidence(
    memo_api, monkeypatch
):
    context, client = memo_api

    def deny_required_quote(request):
        if request.url.path.rstrip("/").endswith("/quote"):
            return httpx.Response(403, json={"error": "Access denied"})
        return response_for(request)

    context.respond = deny_required_quote
    finish = ResearchJobLifecycle.conclude_insufficient_evidence

    async def verify_resume_ineligible_before_terminal(jobs, job_id, owner_id):
        async with context.factory() as session, session.begin():
            assert not await MemoInterruptionRepository(session).record(
                job_id, InterruptionReason.VERIFIED_WORKER_FAILURE
            )
        return await finish(jobs, job_id, owner_id)

    monkeypatch.setattr(
        ResearchJobLifecycle,
        "conclude_insufficient_evidence",
        verify_resume_ineligible_before_terminal,
    )
    submission_id = str(uuid4())
    before = (await client.get("/research-allowance")).json()

    response = await client.post(
        "/analyze?wait=true",
        data={"ticker": "aapl"},
        headers={"Idempotency-Key": submission_id},
    )
    after = (await client.get("/research-allowance")).json()
    await run_analysis_task(context.job_id)
    async with context.factory() as session, session.begin():
        late_failure = await ResearchJobLifecycle(session).fail_preparation(
            context.job_id, RuntimeError("late")
        )
    history = (await client.get("/research-jobs")).json()

    assert response.status_code == 200
    assert late_failure is False
    result = response.json()
    assert result["status"] == "insufficient_evidence"
    assert "Filings were found" in result["message"]
    assert "no citable evidence for a memo" in result["message"]
    job = next(
        item for item in history if item["research_job_id"] == result["research_job_id"]
    )
    assert job["status"] == result["status"]
    assert job["message"] == result["message"]
    acknowledgement = (
        await client.get(f"/research-job-submissions/{submission_id}")
    ).json()
    assert acknowledgement["status"] == result["status"]
    assert acknowledgement["message"] == result["message"]
    assert "memo_recovery" not in job
    assert not context.memo_calls
    assert not context.assessed_questions
    path = f"/research-jobs/{context.job_id}/memo"
    assert (await client.get(path)).status_code == 404
    assert (await client.post(f"{path}/resume")).status_code == 409
    assert after["runs_consumed"] == before["runs_consumed"] + 1
    assert (await client.get("/research-allowance")).json() == after


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_analyze_wait_reads_active_job_when_delivery_finishes_without_output(
    memo_api,
):
    context, client = memo_api
    context.queue_mode = "still_running"
    response = await client.post("/analyze?wait=true", data={"ticker": "aapl"})
    assert response.status_code == 202
    assert response.json()["status"] == "running"
    assert "decision" not in response.json()["message"].lower()
    assert not context.memo_calls
