"""A release pause refuses new ResearchJobs and SEC jobs, yet replays accepted ones."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.endpoints.research_jobs import router
from app.api.endpoints.sec import router as sec_router
from app.api.auth import get_current_user
from app.api.dependencies import get_object_storage
from app.external_apis.adapters.object_storage import ObjectStorage
from database.accounts.models import UserTable
from database.research_jobs.models import UserRunQuota
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.research_jobs.allowances import ResearchAllowanceRepository
from database.crud.research_jobs.submission_control import (
    ResearchSubmissionControlRepository,
)
from database.documents.models import SecFilingProcessingJob
from database.session import get_db


@pytest.fixture
async def submission_app(get_session, monkeypatch):
    user = UserTable(
        username=f"pause-{uuid4().hex[:10]}",
        email=f"{uuid4()}@example.com",
        hashed_password="hash",
        must_change_password=False,
        is_trial=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=5))
    await get_session.commit()
    app = FastAPI()
    app.include_router(router)
    app.include_router(sec_router)
    user_id = user.id

    async def current_user() -> UserTable:
        # A refused submission rolls back this session and expires loaded rows.
        return await get_session.get(UserTable, user_id, populate_existing=True)

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = lambda: get_session
    app.dependency_overrides[get_object_storage] = lambda: AsyncMock(spec=ObjectStorage)
    dispatch = AsyncMock(return_value=object())
    monkeypatch.setattr(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", dispatch
    )
    return app, user_id, dispatch


async def _submit(app: FastAPI, headers: dict[str, str] | None = None):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post("/analyze", data={"ticker": "AAPL"}, headers=headers)


async def _submit_sec_processing(app: FastAPI):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post("/sec-filing-processing-jobs", json={"ticker": "AAPL"})


# Refusal rolls back the request transaction, so setup must already be committed.
@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_paused_submission_is_refused_without_charge_until_resumed(
    submission_app, get_session, monkeypatch
):
    app, user_id, dispatch = submission_app
    sec_dispatch = AsyncMock()
    monkeypatch.setattr(
        "app.api.endpoints.sec.run_sec_filing_processing_task.kiq", sec_dispatch
    )
    control = ResearchSubmissionControlRepository(get_session)
    await control.set_paused(True, reason="Release v1.2.3", operator="release.sh")
    await get_session.commit()

    refused = await _submit(app)
    refused_sec = await _submit_sec_processing(app)

    for response in (refused, refused_sec):
        assert response.status_code == 503
        assert response.headers["Research-Rejection-Reason"] == "submissions_paused"
    assert await ResearchJobRepository(get_session).get_by_user(user_id) == []
    assert (await ResearchAllowanceRepository(get_session).get(user_id)).remaining == 5
    assert not await get_session.scalar(
        select(SecFilingProcessingJob.id).where(
            SecFilingProcessingJob.user_id == user_id
        )
    )
    dispatch.assert_not_awaited()
    sec_dispatch.assert_not_awaited()

    await control.set_paused(False, reason=None, operator="release.sh")
    await get_session.commit()
    accepted = await _submit(app)

    assert accepted.status_code == 200, accepted.text
    assert len(await ResearchJobRepository(get_session).get_by_user(user_id)) == 1
    dispatch.assert_awaited_once()


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_accepted_submission_replays_while_paused_without_new_charge(
    submission_app, get_session
):
    app, user_id, dispatch = submission_app
    identity = {"Idempotency-Key": str(uuid4())}
    accepted = await _submit(app, identity)
    await ResearchSubmissionControlRepository(get_session).set_paused(
        True, reason="Release v1.2.3", operator="release.sh"
    )
    await get_session.commit()

    replayed = await _submit(app, identity)

    assert replayed.status_code == 200
    assert replayed.json()["research_job_id"] == accepted.json()["research_job_id"]
    assert (await ResearchAllowanceRepository(get_session).get(user_id)).remaining == 4
    dispatch.assert_awaited_once()
