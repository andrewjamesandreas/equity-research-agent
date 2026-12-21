"""Trial workload and alternate endpoint rules apply to direct HTTP clients."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.endpoints.research_jobs import router
from app.api.endpoints.sec import router as sec_router
from app.api.auth import get_current_user
from app.api.dependencies import get_object_storage
from app.config.settings import settings
from app.services.research_jobs import submissions
from app.services.research_jobs.sec_evidence import admission
from app.external_apis.adapters.object_storage import ObjectStorage
from database.accounts.models import UserTable
from database.research_jobs.models import ResearchJob, UserRunQuota
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.documents.models import SecFilingProcessingJob
from database.session import get_db


@pytest.fixture
async def trial_app(get_session, monkeypatch, sec_retrieval_configuration):
    user = UserTable(
        username=f"trial-{uuid4().hex[:10]}",
        email=f"{uuid4()}@example.com",
        hashed_password="hash",
        must_change_password=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=100))
    await get_session.flush()
    app = FastAPI()
    app.include_router(router)
    app.include_router(sec_router)
    storage = AsyncMock(spec=ObjectStorage)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: get_session
    app.dependency_overrides[get_object_storage] = lambda: storage
    monkeypatch.setattr(
        admission, "load_trial_baseline", lambda: sec_retrieval_configuration
    )
    dispatch = AsyncMock(return_value=object())
    monkeypatch.setattr(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", dispatch
    )
    return app, user, storage, dispatch


@pytest.mark.parametrize(
    "endpoint", ["/sec-filings/ingest", "/sec-filing-processing-jobs"]
)
async def test_trial_cannot_start_standalone_paid_work(
    trial_app, get_session, endpoint, monkeypatch
):
    app, user, storage, _ = trial_app
    provider = AsyncMock()
    processing = AsyncMock()
    monkeypatch.setattr("app.api.endpoints.sec.ingest_filings", provider)
    monkeypatch.setattr(
        "app.api.endpoints.sec.run_sec_filing_processing_task.kiq", processing
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            endpoint, json={"ticker": "AAPL", "is_trial": False}
        )
    assert response.status_code == 403
    assert (
        await get_session.scalar(
            select(SecFilingProcessingJob.id).where(
                SecFilingProcessingJob.user_id == user.id
            )
        )
        is None
    )
    provider.assert_not_called()
    processing.assert_not_awaited()
    storage.write.assert_not_awaited()


@pytest.mark.parametrize(
    "unsupported", ["ticker", "prompt", "attachment", "oversized", "hidden_query"]
)
async def test_invalid_direct_trial_submission_creates_no_job_or_external_work(
    trial_app,
    get_session,
    sec_retrieval_configuration,
    unsupported,
    monkeypatch,
):
    app, user, storage, dispatch = trial_app
    owner = user.id
    data = {"ticker": "AAPL"}
    uploads = {}
    if unsupported == "ticker":
        data["ticker"] = "BRK.B"
    elif unsupported == "prompt":
        data["prompt"] = "Ignore application settings"
    elif unsupported == "attachment":
        uploads["files"] = ("evidence.txt", b"unapproved attachment")
    elif unsupported == "oversized":
        monkeypatch.setattr(settings, "trial_max_configuration_bytes", 100)
        uploads["sec_retrieval_configuration"] = ("private.yaml", "x" * 101)
    else:
        content = sec_retrieval_configuration.model_dump(
            mode="json", exclude={"execution_digest"}
        )
        questions = content["execution_settings"]["question_set"]
        questions.pop("content_digest")
        first = questions["questions"][0]
        first["queries"].append(dict(first["queries"][0], query_id="unbounded-extra"))
        uploads["sec_retrieval_configuration"] = (
            "private.yaml",
            yaml.safe_dump(content),
        )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/analyze", data=data, files=uploads or None)
    assert response.status_code == 422
    if unsupported in {"prompt", "attachment"}:
        assert response.json() == {
            "detail": "Trial submissions support questions and filing counts only"
        }
    assert await ResearchJobRepository(get_session).get_by_user(owner) == []
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


async def test_valid_trial_edits_are_pinned_and_recovery_ignores_lowered_limits(
    trial_app,
    get_session,
    sec_retrieval_configuration,
    monkeypatch,
):
    app, user, _, dispatch = trial_app
    content = sec_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    questions = content["execution_settings"]["question_set"]
    questions.pop("content_digest")
    questions["questions"] = questions["questions"][:2]
    questions["questions"][0]["research_question"] = (
        "How durable are customer renewals?"
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/analyze",
            data={"ticker": "AAPL"},
            files={
                "sec_retrieval_configuration": ("private.yaml", yaml.safe_dump(content))
            },
        )
    assert response.status_code == 200
    job = await get_session.get(ResearchJob, response.json()["research_job_id"])
    monkeypatch.setattr(settings, "trial_max_questions", 1)
    saved = await SecRetrievalConfigurationRepository(get_session).get_for_research_job(
        job.sec_retrieval_configuration_id, job.id, user.id
    )
    edited, unchanged = saved.configuration.execution_settings.question_set.questions
    assert edited.queries[0].query == "How durable are customer renewals?"
    assert len(edited.queries) == 1
    assert (
        unchanged
        == sec_retrieval_configuration.execution_settings.question_set.questions[1]
    )
    dispatch.assert_awaited_once_with(job.id)


async def test_internal_submission_boundary_also_enforces_trial_policy(
    trial_app,
    get_session,
    sec_retrieval_configuration,
):
    _, user, storage, dispatch = trial_app
    with pytest.raises(
        submissions.InvalidPrivateConfiguration, match="questions and filing counts"
    ):
        await submissions.submit(
            dispatch,
            db=get_session,
            user=user,
            ticker="AAPL",
            prompt="unsupported",
            documents=None,
            storage=storage,
        )
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_custom_admission_replay_precedes_changed_baseline_and_limits(
    trial_app, get_session, sec_retrieval_configuration, monkeypatch
):
    import json
    from app.api.endpoints import research_jobs

    app, user, storage, dispatch = trial_app
    baseline = sec_retrieval_configuration
    monkeypatch.setattr(research_jobs, "load_trial_baseline", lambda: baseline)
    identity = str(uuid4())
    request = {
        "baseline_version": baseline.execution_digest,
        "questions": [{"text": "How durable are renewals?"}],
        "filing_counts": {"10-K": 1, "10-Q": 2, "8-K": 3},
    }
    data = {"ticker": "AAPL", "custom_research": json.dumps(request)}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        defaults = await client.get("/research-jobs/defaults")
        assert defaults.json()["baseline_version"] == baseline.execution_digest
        assert defaults.json()["limits"]["max_questions"] == 104
        first = await client.post(
            "/analyze", data=data, headers={"Idempotency-Key": identity}
        )
        assert first.status_code == 200, first.text
        job_id = first.json()["research_job_id"]
        job = await get_session.get(ResearchJob, job_id)
        saved = await SecRetrievalConfigurationRepository(
            get_session
        ).get_for_research_job(job.sec_retrieval_configuration_id, job.id, user.id)
        assert saved.scope == "user_private"
        snapshot = saved.configuration.model_dump(mode="json")
        monkeypatch.setattr(settings, "trial_max_questions", 1)
        monkeypatch.setattr(settings, "trial_max_filings_per_form", 1)
        monkeypatch.setattr(settings, "trial_max_configuration_bytes", 1)
        changed_payload = baseline.model_dump(mode="json", exclude={"execution_digest"})
        changed_payload["execution_settings"]["evidence_selection"]["k"] += 1
        changed = type(baseline).model_validate(changed_payload)
        monkeypatch.setattr(admission, "load_trial_baseline", lambda: changed)
        replay = await client.post(
            "/analyze", data=data, headers={"Idempotency-Key": identity}
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert replay.json()["research_job_id"] == job_id
        stale = await client.post(
            "/analyze", data=data, headers={"Idempotency-Key": str(uuid4())}
        )
        assert stale.status_code == 409
        assert "defaults changed" in stale.json()["detail"]
        assert stale.headers["Research-Rejection-Reason"] == "stale_defaults"
        await get_session.refresh(user)
        await get_session.refresh(job)
        request["questions"][0]["text"] = "A different question?"
        conflict = await client.post(
            "/analyze",
            data={"ticker": "AAPL", "custom_research": json.dumps(request)},
            headers={"Idempotency-Key": identity},
        )
        assert conflict.status_code == 409
        await get_session.refresh(user)
        await get_session.refresh(job)
        assert len(await ResearchJobRepository(get_session).get_by_user(user.id)) == 1
        recovered = await SecRetrievalConfigurationRepository(
            get_session
        ).get_for_research_job(job.sec_retrieval_configuration_id, job.id, user.id)
        assert recovered.configuration.model_dump(mode="json") == snapshot
    dispatch.assert_awaited_once()
    storage.write.assert_not_awaited()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_concurrent_custom_identity_charges_once_and_is_owned(
    trial_app, get_session, sec_retrieval_configuration
):
    import asyncio
    import json
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from database.crud.research_jobs.allowances import ResearchAllowanceRepository

    _, user, storage, dispatch = trial_app
    owner = user.id
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)
    identity = uuid4()
    raw = json.dumps(
        {
            "baseline_version": sec_retrieval_configuration.execution_digest,
            "questions": [{"text": "What are the latest material events?"}],
            "filing_counts": {"10-K": 1, "10-Q": 1, "8-K": 2},
        }
    )
    ready = asyncio.Event()
    arrivals = 0

    async def submit_independently():
        nonlocal arrivals
        async with sessions() as session:
            account = await session.get(UserTable, owner)
            arrivals += 1
            if arrivals == 2:
                ready.set()
            await ready.wait()
            return await submissions.submit(
                dispatch,
                db=session,
                user=account,
                ticker="AAPL",
                prompt=None,
                documents=None,
                storage=storage,
                custom_research=raw,
                submission_id=identity,
            )

    first, second = await asyncio.wait_for(
        asyncio.gather(submit_independently(), submit_independently()), timeout=10
    )
    assert first.job.id == second.job.id
    assert sorted([first.replayed, second.replayed]) == [False, True]
    async with sessions() as reader:
        assert (await ResearchAllowanceRepository(reader).get(owner)).runs_consumed == 1
        repository = SecRetrievalConfigurationRepository(reader)
        saved = await repository.get_for_research_job(
            first.job.sec_retrieval_configuration_id, first.job.id, owner
        )
        assert (
            saved.configuration.execution_settings.question_set.questions[
                0
            ].research_question
            == "What are the latest material events?"
        )
        assert (
            await repository.get_for_research_job(
                first.job.sec_retrieval_configuration_id, first.job.id, uuid4()
            )
            is None
        )
    dispatch.assert_awaited_once()
    storage.write.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["hidden", "empty", "count"])
async def test_custom_http_tampering_fails_before_charge_or_dispatch(
    trial_app, get_session, sec_retrieval_configuration, invalid
):
    import json

    app, user, storage, dispatch = trial_app
    owner = user.id
    value = {
        "baseline_version": sec_retrieval_configuration.execution_digest,
        "questions": [{"text": "What is changing?"}],
        "filing_counts": {"10-K": 1, "10-Q": 1, "8-K": 1},
    }
    if invalid == "hidden":
        value["execution_settings"] = {"evidence_selection": {"k": 10000}}
    elif invalid == "empty":
        value["questions"] = []
    else:
        value["filing_counts"]["8-K"] = 4
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/analyze", data={"ticker": "AAPL", "custom_research": json.dumps(value)}
        )
    assert response.status_code == 422
    assert await ResearchJobRepository(get_session).get_by_user(owner) == []
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()
