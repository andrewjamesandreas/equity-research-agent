# ruff: noqa: F811 - imported pipeline fixtures are consumed by pytest

"""Synthetic provider evidence through the one-request writer and owned HTTP read."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import func, select, update

from app.agents import model_requests
from app.api.endpoints.research_jobs import router
from app.api.auth import SESSION_COOKIE, create_access_token
from app.api.dependencies import get_object_storage
from app.config.settings import settings
from app.services.research_jobs import pipeline
from app.services.research_jobs.question_assessment.inputs import ResearchJobContext
from app.services.research_jobs.question_assessment.assessment_set import (
    prepare_question_assessment_set,
)
from app.services.research_jobs.research_memo import delivery as memo_delivery
from app.services.research_jobs.research_memo.inputs import MemoWriter
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.writer import MemoWriterResult
from app.task_queue.worker import resume_memo_task, run_analysis_task
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJobWorkflowVersion,
    UserRunQuota,
)
from database.crud.accounts import BrowserSessionRepository
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.research_memo.memo_interruptions import (
    InterruptionReason,
    MemoInterruptionRepository,
)
from database.crud.research_memo.research_memos import ResearchMemoRepository
from database.crud.research_jobs.submission_control import (
    ResearchSubmissionControlRepository,
)
from database.research_memo.models import (
    ResearchMemoAttempt,
    ResearchMemoInterruption,
    ResearchMemoRun,
)
from database.session import get_db
from financial_publication_fixtures import selected as selected
from test_financial_memo_pipeline import (
    configured_pipeline as configured_pipeline,
    financial_pipeline as financial_pipeline,
    isolated_pipeline_sessions as isolated_pipeline_sessions,
    pipeline_workflow_version as pipeline_workflow_version,
)
from test_financial_preparation import response_for
import test_research_job_sec_evidence as sec_evidence_tests


pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)


def annual_response(request: httpx.Request) -> httpx.Response:
    """Supply two comparable annual periods and three distinct peer observations."""
    symbol = request.url.params["symbol"]
    endpoint = request.url.path.rstrip("/").rsplit("/", 1)[-1]
    if endpoint == "stock-peers":
        data = [{"symbol": peer} for peer in ("MSFT", "GOOG", "META", "MSFT", "AAPL")]
    elif endpoint == "key-metrics-ttm":
        data = [
            {
                "symbol": symbol,
                "returnOnEquityTTM": {
                    "AAPL": 0.4,
                    "MSFT": 0.2,
                    "GOOG": 0.3,
                    "META": 0.5,
                }[symbol],
            }
        ]
    elif endpoint == "quote":
        return response_for(request)
    elif request.url.params["period"] == "quarter":
        data = []
    else:
        values = {
            "income-statement": [
                {
                    "revenue": 100,
                    "operatingIncome": 10,
                    "netIncome": 8,
                    "weightedAverageShsOutDil": 10,
                },
                {
                    "revenue": 120,
                    "operatingIncome": 18,
                    "netIncome": 12,
                    "weightedAverageShsOutDil": 12,
                },
            ],
            "balance-sheet-statement": [
                {
                    "totalDebt": 30,
                    "cashAndCashEquivalents": 10,
                    "totalCurrentAssets": 40,
                    "totalCurrentLiabilities": 20,
                },
                {
                    "totalDebt": 28,
                    "cashAndCashEquivalents": 14,
                    "totalCurrentAssets": 44,
                    "totalCurrentLiabilities": 20,
                },
            ],
            "cash-flow-statement": [
                {"operatingCashFlow": 12, "capitalExpenditure": -4, "freeCashFlow": 8},
                {"operatingCashFlow": 16, "capitalExpenditure": -5, "freeCashFlow": 11},
            ],
        }
        data = [
            {
                "symbol": symbol,
                "date": f"{year}-12-31",
                "filingDate": f"{year + 1}-02-01",
                "period": "FY",
                "fiscalYear": str(year),
                "reportedCurrency": "USD",
                **row,
            }
            for year, row in zip((2024, 2025), values[endpoint], strict=True)
        ]
    return httpx.Response(200, json=data)


@pytest.fixture
async def acceptance_api(financial_pipeline, monkeypatch):
    context = financial_pipeline
    async with context.factory() as session, session.begin():
        owner = await session.get(UserTable, context.user_id)
        owner.must_change_password = False
        owner.is_trial = False

    async def database():
        async with context.factory() as session:
            yield session

    class QueuedTask:
        async def wait_result(self, *, timeout):
            await run_analysis_task(context.job_id)
            return SimpleNamespace(is_err=False)

    async def dispatch(job_id):
        async with context.factory() as session:
            job = await ResearchJobRepository(session).get_by_id_private(
                job_id, context.user_id
            )
            assert job is not None
            assert job.workflow_version == ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2
        context.job_id = job_id
        return QueuedTask()

    monkeypatch.setattr(run_analysis_task, "kiq", dispatch)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_object_storage] = lambda: context.storage
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {create_access_token(context.user_id)}"},
    ) as client:
        yield context, client


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_interrupted_memo_uses_the_same_publications_with_one_queued_resume(
    acceptance_api, monkeypatch
):
    context, client = acceptance_api
    context.respond = annual_response
    job = f"/research-jobs/{context.job_id}"
    load_input = ResearchMemoRepository._load_input
    selections = []
    fail_selection = True

    async def fail_before_claim(
        repository,
        research_job_id,
        user_id,
        batch_id,
        assessment_set_id,
        financial_analysis_set_id,
    ):
        selections.append((assessment_set_id, financial_analysis_set_id))
        if fail_selection:
            raise RuntimeError("Controlled failure before memo selection")
        return await load_input(
            repository,
            research_job_id,
            user_id,
            batch_id,
            assessment_set_id,
            financial_analysis_set_id,
        )

    monkeypatch.setattr(ResearchMemoRepository, "_load_input", fail_before_claim)
    with pytest.raises(RuntimeError, match="Controlled failure"):
        await run_analysis_task(context.job_id)

    async with context.factory() as session, session.begin():
        (await session.get(UserRunQuota, context.user_id)).run_limit = 0
        owner = await session.get(UserTable, context.user_id)
        cookie = await BrowserSessionRepository(session).create(owner)
        other = UserTable(
            username="unrelated-owner",
            email="unrelated-owner@example.com",
            hashed_password="hash",
            must_change_password=False,
        )
        session.add(other)
        await session.flush()
        foreign_token = create_access_token(other.id)
    foreign = await client.post(
        f"{job}/memo/resume", headers={"Authorization": f"Bearer {foreign_token}"}
    )
    assert foreign.status_code == 404
    client.headers.pop("Authorization")
    client.cookies.set(SESSION_COOKIE, cookie)
    monkeypatch.setattr(settings, "browser_origin", "http://test")
    assert (await client.post(f"{job}/memo/resume")).status_code == 403
    client.headers["Origin"] = "http://test"
    allowance = (await client.get("/research-allowance")).json()
    assert allowance["remaining"] == 0
    (interrupted,) = (await client.get("/research-jobs")).json()
    assert interrupted["memo_recovery"] == {
        "status": "interrupted",
        "reason": "memo_start_failed",
    }
    requests_before = list(context.requests)

    dispatch = AsyncMock(side_effect=RuntimeError("Broker unavailable"))
    monkeypatch.setattr(resume_memo_task, "kiq", dispatch)
    response = await client.post(f"{job}/memo/resume")
    assert response.status_code == 503
    assert response.json()["detail"] == "Could not queue memo recovery. Try again."
    # A fresh request session sees the cleared reservation, so it was committed.
    (still_interrupted,) = (await client.get("/research-jobs")).json()
    assert still_interrupted["memo_recovery"] == {
        "status": "interrupted",
        "reason": "dispatch_failed",
    }

    dispatch.reset_mock(side_effect=True)
    responses = await asyncio.gather(
        client.post(f"{job}/memo/resume"),
        client.post(f"{job}/memo/resume"),
    )
    assert [response.status_code for response in responses] == [202, 202]
    dispatch.assert_awaited_once()
    (job_id, token) = dispatch.await_args.args
    assert job_id == context.job_id
    (queued,) = (await client.get("/research-jobs")).json()
    assert queued["memo_recovery"]["status"] == "queued"

    async with context.factory() as session, session.begin():
        await session.execute(
            update(ResearchMemoInterruption)
            .where(ResearchMemoInterruption.research_job_id == job_id)
            .values(dispatch_expires_at=func.clock_timestamp() - timedelta(seconds=1))
        )
    (delayed,) = (await client.get("/research-jobs")).json()
    assert delayed["memo_recovery"]["status"] == "delayed"
    with pytest.raises(RuntimeError, match="Controlled failure"):
        await resume_memo_task(job_id, token)
    (retryable,) = (await client.get("/research-jobs")).json()
    assert retryable["memo_recovery"] == {
        "status": "interrupted",
        "reason": "memo_start_failed",
    }

    fail_selection = False
    dispatch.reset_mock()
    assert (await client.post(f"{job}/memo/resume")).status_code == 202
    dispatch.assert_awaited_once()
    _, retry_token = dispatch.await_args.args
    assert retry_token != token
    await asyncio.gather(
        resume_memo_task(job_id, token),
        resume_memo_task(job_id, retry_token),
        resume_memo_task(job_id, retry_token),
    )
    memo = await client.get(f"{job}/memo")
    assert memo.status_code == 200
    assert memo.json()["research_job_id"] == str(job_id)
    assert len(selections) >= 2
    assert set(selections) == {selections[0]}
    assert context.requests == requests_before
    assert len(context.memo_calls) == 1
    assert (await client.get("/research-allowance")).json() == allowance
    assert (await client.post(f"{job}/memo/resume")).status_code == 409


@pytest.fixture
def valid_research_job_id(acceptance_api):
    """Seed the financial selection for the same job as the HTTP client."""
    context, _ = acceptance_api
    return context.job_id


@pytest.fixture
async def saved_recovery_api(acceptance_api, selected):
    """Publish both inputs for an active job before any writer has claimed it."""
    context, client = acceptance_api
    publish, job_id, owner, _ = selected
    job = await pipeline.start_research_job(job_id, session_factory=context.factory)
    assert job is not None
    assessments = await prepare_question_assessment_set(
        packet=context.packet,
        context=ResearchJobContext(
            research_job_id=job_id,
            owner_user_id=owner,
            ticker=job.ticker,
            packet_id=context.packet.id,
        ),
        session_factory=context.factory,
    )
    financial = await publish(job_id, owner)
    return context, client, assessments.id, financial.id


@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "empty", "layer": "packet"}], indirect=True
)
async def test_verified_worker_failure_resumes_from_saved_publications_outside_release_drain(
    saved_recovery_api, monkeypatch
):
    """Only an operator-verified interruption makes an older running job resumable.

    Release drain waits only for queued resumes, and a pause refuses new ones.
    """
    context, client, assessment_id, financial_id = saved_recovery_api
    resume_path = f"/research-jobs/{context.job_id}/memo/resume"

    async def active_ids() -> list:
        async with context.factory() as session:
            repository = ResearchSubmissionControlRepository(session)
            return [job.id for job in await repository.active_jobs()]

    async def set_paused(paused: bool) -> None:
        async with context.factory() as session, session.begin():
            await ResearchSubmissionControlRepository(session).set_paused(
                paused, reason="Release v1.2.3" if paused else None, operator="ops"
            )

    assert (await client.post(resume_path)).status_code == 409
    assert await active_ids() == [context.job_id]
    async with context.factory() as session, session.begin():
        assert await MemoInterruptionRepository(session).record(
            context.job_id, InterruptionReason.VERIFIED_WORKER_FAILURE
        )
    (interrupted,) = (await client.get("/research-jobs")).json()
    assert interrupted["memo_recovery"] == {
        "status": "interrupted",
        "reason": "verified_worker_failure",
    }
    assert await active_ids() == []

    send = AsyncMock()
    monkeypatch.setattr(resume_memo_task, "kiq", send)
    await set_paused(True)
    refused = await client.post(resume_path)
    assert refused.status_code == 503
    assert refused.headers["Research-Rejection-Reason"] == "submissions_paused"
    send.assert_not_awaited()

    await set_paused(False)
    assert (await client.post(resume_path)).status_code == 202
    send.assert_awaited_once()
    assert await active_ids() == [context.job_id]
    async with context.factory() as session, session.begin():
        await session.execute(
            update(ResearchMemoInterruption)
            .where(ResearchMemoInterruption.research_job_id == context.job_id)
            .values(dispatch_expires_at=func.clock_timestamp() - timedelta(seconds=1))
        )
    assert await active_ids() == []

    await resume_memo_task(*send.await_args.args)
    assert (
        await client.get(f"/research-jobs/{context.job_id}/memo")
    ).status_code == 200
    assert context.memo_calls == [assessment_id]
    assert not context.requests
    async with context.factory() as session:
        assert (
            await session.scalar(
                select(ResearchMemoRun.financial_analysis_set_id).where(
                    ResearchMemoRun.research_job_id == context.job_id
                )
            )
            == financial_id
        )


@pytest.mark.parametrize(
    "configured_pipeline", [{"questions": "empty", "layer": "packet"}], indirect=True
)
@pytest.mark.parametrize("owner_requeues", [False, True], ids=["redelivery", "owner"])
async def test_expired_resumed_writer_recovers_its_original_run_once(
    saved_recovery_api, monkeypatch, owner_requeues
):
    context, client, assessment_id, financial_id = saved_recovery_api
    job_id = context.job_id
    resume_path = f"/research-jobs/{job_id}/memo/resume"
    async with context.factory() as session, session.begin():
        assert await MemoInterruptionRepository(session).record(
            job_id, InterruptionReason.MEMO_START_FAILED
        )
    send = AsyncMock()
    monkeypatch.setattr(resume_memo_task, "kiq", send)
    assert (await client.post(resume_path)).status_code == 202
    _, token = send.await_args.args

    class WorkerExited(BaseException):
        """Simulate process loss before the writer can persist an outcome."""

    with monkeypatch.context() as crashed:
        crashed.setattr(
            memo_delivery, "write_memo", AsyncMock(side_effect=WorkerExited)
        )
        with pytest.raises(WorkerExited):
            await resume_memo_task(job_id, token)
    (running,) = (await client.get("/research-jobs")).json()
    assert "memo_recovery" not in running
    assert (await client.post(resume_path)).status_code == 409

    async with context.factory() as session, session.begin():
        run = (
            await session.scalars(
                select(ResearchMemoRun).where(ResearchMemoRun.research_job_id == job_id)
            )
        ).one()
        pins = (run.id, run.input_digest, run.configuration_digest)
        past = func.clock_timestamp() - timedelta(seconds=1)
        await session.execute(
            update(ResearchMemoRun)
            .where(ResearchMemoRun.id == run.id)
            .values(claim_expires_at=past)
        )
        await session.execute(
            update(ResearchMemoAttempt)
            .where(ResearchMemoAttempt.run_id == run.id)
            .values(
                started_at=func.clock_timestamp() - timedelta(minutes=10),
                expires_at=past,
            )
        )
    (lost,) = (await client.get("/research-jobs")).json()
    assert lost["memo_recovery"] == {
        "status": "interrupted",
        "reason": "writer_interrupted",
    }
    replacement = token
    if owner_requeues:
        assert (await client.post(resume_path)).status_code == 202
        _, replacement = send.await_args.args
        assert replacement != token
    await asyncio.gather(
        resume_memo_task(job_id, token), resume_memo_task(job_id, replacement)
    )

    assert context.memo_calls == [assessment_id]
    assert not context.requests
    assert (await client.get(f"/research-jobs/{job_id}/memo")).status_code == 200
    async with context.factory() as session:
        run = (
            await session.scalars(
                select(ResearchMemoRun).where(ResearchMemoRun.research_job_id == job_id)
            )
        ).one()
        assert (run.id, run.input_digest, run.configuration_digest) == pins
        assert run.financial_analysis_set_id == financial_id
        assert list(
            await session.scalars(
                select(ResearchMemoAttempt.status)
                .where(ResearchMemoAttempt.run_id == run.id)
                .order_by(ResearchMemoAttempt.attempt_number)
            )
        ) == ["expired", "completed"]
        assert await session.get(ResearchMemoInterruption, job_id) is None


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_filings_only_memo_resumes_original_evidence_after_fmp_recovers(
    acceptance_api, monkeypatch
):
    context, client = acceptance_api
    context.assessment_status = "partial"

    def deny_quote(request):
        if request.url.path.rstrip("/").endswith("/quote"):
            return httpx.Response(403, json={"error": "Access denied"})
        return response_for(request)

    context.respond = deny_quote
    original_allowance = (await client.get("/research-allowance")).json()
    submitted = await client.post("/analyze", data={"ticker": "aapl"})
    assert submitted.status_code == 200
    job_id = context.job_id
    assert submitted.json()["research_job_id"] == str(job_id)
    path = f"/research-jobs/{job_id}"
    with monkeypatch.context() as first_delivery:
        first_delivery.setattr(
            ResearchMemoRepository,
            "_load_input",
            AsyncMock(side_effect=RuntimeError("Controlled pre-claim interruption")),
        )
        with pytest.raises(RuntimeError, match="Controlled pre-claim interruption"):
            await run_analysis_task(job_id)
    async with context.factory() as session:
        interruption = await session.get(ResearchMemoInterruption, job_id)
        assert interruption is not None
        assert interruption.financial_analysis_set_id is None
        assert interruption.financial_unavailability_job_id == job_id
        assessment_set_id = interruption.assessment_set_id
    charged_allowance = (await client.get("/research-allowance")).json()
    assert charged_allowance["remaining"] == original_allowance["remaining"] - 1
    initial_requests = list(context.requests)
    context.respond = annual_response
    assess = AsyncMock(
        side_effect=AssertionError("SEC must not run during memo resume")
    )
    monkeypatch.setattr(pipeline, "prepare_sec_research", assess)
    dispatch = AsyncMock()
    monkeypatch.setattr(resume_memo_task, "kiq", dispatch)

    async def write(*, inputs, configuration, load_sec_excerpts):
        assert inputs.assessment_set_id == assessment_set_id
        assert configuration.writer is MemoWriter.FILINGS_ONLY
        (passage,) = inputs.passages
        return MemoWriterResult(
            ResearchMemoOutput(
                research_memo=f"The filing discusses revenue growth [[passage:{passage.passage_id}]].",
                assumptions=[],
                ranked_research_backlog=[],
            ),
            {"requests": 1},
        )

    monkeypatch.setattr(memo_delivery, "write_memo", write)

    assert (await client.post(f"{path}/memo/resume")).status_code == 202
    dispatch.assert_awaited_once()
    await resume_memo_task(*dispatch.await_args.args)

    memo = await client.get(f"{path}/memo")
    assert memo.status_code == 200
    assert memo.json()["assessment_set_id"] == str(assessment_set_id)
    assert "financial_analysis" not in memo.json()
    assert context.requests == initial_requests
    assess.assert_not_awaited()
    assert (await client.get("/research-allowance")).json() == charged_allowance


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_fmp_denial_still_publishes_owned_filings_only_memo_and_questions(
    acceptance_api, monkeypatch
):
    context, client = acceptance_api
    denied = asyncio.Event()

    def deny_required_quote(request):
        if request.url.path.rstrip("/").endswith("/quote"):
            denied.set()
            return httpx.Response(403, json={"error": "Access denied"})
        return response_for(request)

    context.respond = deny_required_quote
    context.assessment_release.clear()
    propose = sec_evidence_tests._assessment_proposal

    def contextual_finding(question_input, status):
        return {
            **propose(question_input, "partial"),
            "status": "insufficient_evidence",
            "answer": None,
        }

    monkeypatch.setattr(sec_evidence_tests, "_assessment_proposal", contextual_finding)
    writer_calls = []

    async def write(messages, info):
        payload = json.loads(
            next(
                part.content.rsplit("\n", 1)[-1]
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            )
        )
        assert not info.function_tools
        assert "financial_analysis" not in payload
        assert payload["evidence_coverage"] == {
            "citable_sec_passage_count": 1,
            "statement_periods": [],
            "relative_valuation": [],
        }
        (assessment,) = payload["assessment_input"]["assessments"]
        assert assessment["status"] == "insufficient_evidence"
        label = assessment["findings"][0]["citation_labels"][0]
        span = label.partition(".")[2]
        excerpt = assessment["span_excerpts"][span]
        assert "Revenue growth" in excerpt
        writer_calls.append(label)
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": f"The filing discusses revenue growth [[passage:{label}]].",
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    monkeypatch.setattr(
        model_requests,
        "litellm_model",
        lambda *args, **kwargs: FunctionModel(write),
    )

    async with asyncio.TaskGroup() as tasks:
        submission = tasks.create_task(
            client.post("/analyze?wait=true", data={"ticker": "aapl"})
        )
        await asyncio.wait_for(denied.wait(), timeout=10)
        context.assessment_release.set()
    response = submission.result()

    assert response.status_code == 200
    body = response.json()
    path = f"/research-jobs/{context.job_id}"
    saved = await client.get(f"{path}/memo")
    assert saved.status_code == 200
    assert saved.json() == body
    assert len(writer_calls) == 1
    (passage,) = body["cited_passages"]
    assert "Revenue growth" in passage["exact_excerpt"]
    text = body["research_memo"]
    assert f"[[passage:{passage['passage_id']}]]" in text
    assert "Relative Valuation" not in text
    assert "Supporting notes" in text
    assert text.count("comparable trading multiple") == 1
    assert "[[financial:" not in text
    assert not {
        "financial_analysis",
        "cited_financial_evidence",
        "charts",
    }.intersection(body)

    questions = await client.get(f"{path}/questions")
    assert questions.status_code == 200
    (question,) = questions.json()
    assert question["status"] == "insufficient_evidence"
    assert question["findings"][0]["passage_ids"] == [passage["passage_id"]]
    citation = await client.get(f"{path}/questions/citations/{passage['passage_id']}")
    assert citation.status_code == 200
    assert citation.json()["exact_excerpt"] == passage["exact_excerpt"]

    async with context.factory() as session:
        run, attempt = (
            await session.execute(
                select(ResearchMemoRun, ResearchMemoAttempt)
                .join(
                    ResearchMemoAttempt,
                    ResearchMemoAttempt.run_id == ResearchMemoRun.id,
                )
                .where(ResearchMemoRun.research_job_id == context.job_id)
            )
        ).one()
    assert run.status == attempt.status == "completed"
    assert run.financial_analysis_set_id is None
    assert run.cited_financial_evidence == []
    assert attempt.execution_snapshot["model_usage"]["requests"] == 1


@pytest.mark.parametrize("configured_pipeline", [{"questions": "cited"}], indirect=True)
async def test_cited_financial_memo_from_provider_acquisition_to_authenticated_api(
    acceptance_api, monkeypatch
):
    context, client = acceptance_api
    context.respond = annual_response
    context.assessment_status = "partial"
    writer_calls = []

    async def write(messages, info):
        payload = json.loads(
            next(
                part.content.rsplit("\n", 1)[-1]
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            )
        )
        assert not info.function_tools
        assert [tool.name for tool in info.output_tools] == ["final_result"]
        assert info.model_settings["max_tokens"] == 24_000
        assert info.model_settings["openai_reasoning_effort"] == "low"
        assessment = payload["assessment_input"]["assessments"][0]
        label = assessment["findings"][0]["citation_labels"][0]
        prefix, span = label.split(".")
        assert prefix == assessment["citation_label_prefix"]
        assert "Revenue growth" in assessment["span_excerpts"][span]

        financial = payload["financial_analysis"]
        writer_calls.append(financial["id"])
        observations = financial["observations"]
        statement = next(item for item in observations if item["kind"] == "statement")
        quote = next(item for item in observations if item["kind"] == "quote")
        growth = next(
            item
            for item in observations
            if item["kind"] == "calculation"
            and item["observation"]["formula_id"] == "revenue.growth.v1"
            and item["observation"]["value"] is not None
        )
        roe = next(
            item
            for item in observations
            if item["kind"] == "peer_metric"
            and item["observation"]["metric"] == "return_on_equity"
        )
        assert growth["observation"]["value"] == pytest.approx(0.2)
        assert roe["observation"]["included_symbols"] == ["MSFT", "GOOG", "META"]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": (
                            f"Reported financial inputs cover FY2024 and FY2025 {statement['citation']}. "
                            f"Revenue increased from USD 100 to USD 120, or 20% {growth['citation']}. "
                            f"The observed quote is 123 {quote['citation']}. "
                            f"Peer ROE values are 20%, 30% and 50%; the eligible median is 30% {roe['citation']}. "
                            f"The filing discusses revenue growth and customers [[passage:{label}]]. "
                            "Analytical Inference: growth alone does not establish durable pricing power. "
                            "Only two annual observations are available, and peer membership does not establish economic comparability."
                        ),
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    def transport(provider_route, model_alias, provider):
        assert model_alias == "gpt-6.2-sol"
        return FunctionModel(write)

    monkeypatch.setattr(model_requests, "litellm_model", transport)
    response = await client.post("/analyze?wait=true", data={"ticker": "aapl"})
    assert response.status_code == 200
    body = response.json()
    saved = await client.get(f"/research-jobs/{context.job_id}/memo")
    assert saved.json() == body
    assert len(writer_calls) == 1
    (passage,) = body["cited_passages"]
    assert "Revenue growth" in passage["exact_excerpt"]
    assert f"[[passage:{passage['passage_id']}]]" in body["research_memo"]
    evidence = body["cited_financial_evidence"]
    assert [item["kind"] for item in evidence] == [
        "statement",
        "calculation",
        "quote",
        "peer_metric",
    ]
    assert evidence[1]["observation"]["value"] == pytest.approx(0.2)
    assert [item["value"] for item in evidence[1]["observation"]["inputs"]] == [
        100,
        120,
    ]
    assert evidence[2]["observation"]["market_price"] == 123
    roe = evidence[3]["observation"]
    assert roe["median"] == 0.3
    assert roe["valid_count"] == 3
    assert roe["included_symbols"] == ["MSFT", "GOOG", "META"]
    assert [item["measure"]["value"] for item in roe["peers"]] == [0.2, 0.3, 0.5]
    assert roe["subject"]["measure"]["value"] == 0.4
    assert (
        len(body["financial_analysis"]["content"]["peer_comparison"]["metrics"]) == 42
    )
    calculations = body["financial_analysis"]["content"]["calculations"]
    for formula, expected in (
        ("operating_income.margin.v1", [0.1, 0.15]),
        ("net_income.per_diluted_share.v1", [0.8, 1.0]),
        ("free_cash_flow.ocf_plus_signed_capex.v1", [8, 11]),
    ):
        assert [
            item["value"] for item in calculations if item["formula_id"] == formula
        ] == expected
    assert evidence[0]["sources"]["payloads"][0]["observed_at"]
    requests_before = len(context.requests)
    await run_analysis_task(context.job_id)
    assert len(context.requests) == requests_before
    assert len(writer_calls) == 1
    for route in ("decision", "reasoning-trace"):
        assert (
            await client.get(f"/research-jobs/{context.job_id}/{route}")
        ).status_code == 404


@pytest.mark.parametrize(
    "configured_pipeline", [{"form_type": "10-Q", "questions": "mixed"}], indirect=True
)
async def test_quarterly_only_memo_exposes_missing_subject_ttm_and_explicit_limitations(
    acceptance_api, monkeypatch
):
    context, client = acceptance_api

    def respond(request):
        if request.url.path.rstrip("/").endswith("key-metrics-ttm"):
            data = (
                []
                if request.url.params["symbol"] == "AAPL"
                else [{"symbol": "MSFT", "returnOnEquityTTM": 0.2}]
            )
            return httpx.Response(200, json=data)
        return response_for(request)

    context.respond = respond

    async def write(messages, info):
        payload = json.loads(
            next(
                part.content.rsplit("\n", 1)[-1]
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            )
        )
        assert not info.function_tools
        financial = payload["financial_analysis"]
        subject = next(
            item["observation"]
            for item in financial["observations"]
            if item["kind"] == "ttm" and item["observation"]["symbol"] == "AAPL"
        )
        assert subject["unavailable_reason"] == "coverage_unavailable"
        annual = [
            item
            for item in payload["assessment_input"]["assessments"]
            if "10k" in item["question"]["question_id"]
        ]
        assert annual and all(
            item["status"] == "insufficient_evidence" for item in annual
        )
        statement = next(
            item
            for item in financial["observations"]
            if item["kind"] == "statement" and item["observation"]["period"] == "Q1"
        )
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": (
                            f"Only Q1 2026 quarterly financials are available {statement['citation']}. "
                            "Annual history and annual SEC evidence are unavailable. "
                            "Subject TTM coverage is unavailable; no quarter is annualized or TTM reconstructed, "
                            "so no subject premium or discount is asserted. One peer cannot support a median. "
                            "Quarterly cash-flow duration is unknown, preventing comparable cash-flow calculations."
                        ),
                        "assumptions": [],
                        "ranked_research_backlog": [],
                    },
                )
            ]
        )

    monkeypatch.setattr(
        model_requests,
        "litellm_model",
        lambda *args, **kwargs: FunctionModel(write),
    )
    response = await client.post("/analyze?wait=true", data={"ticker": "aapl"})
    assert response.status_code == 200
    body = response.json()
    assert "no subject premium or discount" in body["research_memo"]
    assert (
        "Annual history and annual SEC evidence are unavailable"
        in body["research_memo"]
    )
    content = body["financial_analysis"]["content"]
    assert {
        item["period"] for item in content["preparation"]["inputs"]["financial_drafts"]
    } == {"Q1"}
    subject = next(
        item for item in content["ttm_snapshots"] if item["symbol"] == "AAPL"
    )
    assert subject["unavailable_reason"] == "coverage_unavailable"
    roe = next(
        item
        for item in content["peer_comparison"]["metrics"]
        if item["metric"] == "return_on_equity"
    )
    assert roe["subject"]["measure"] is None
    assert roe["valid_count"] == 1 and roe["median"] is None
    assert "unknown_flow_duration" in content["gaps"]
    assert "ttm:AAPL:coverage_unavailable" in content["gaps"]
    assert (await client.get(f"/research-jobs/{context.job_id}/memo")).json() == body
