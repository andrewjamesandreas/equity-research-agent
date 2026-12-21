"""Combined pilot contract across browser auth, allowance and workload admission."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.endpoints.research_jobs import router as api_router
from app.api.auth import router as auth_router
from app.api.dependencies import get_object_storage
from app.config.settings import settings
from app.services.accounts import hash_password
from app.services.research_jobs.sec_evidence import admission
from database.accounts.models import UserTable
from database.research_jobs.models import UserRunQuota
from database.crud.research_jobs.allowances import ResearchAllowanceRepository
from database.session import get_db


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_browser_replays_accepted_submission_after_admission_limits_drop(
    get_session,
    monkeypatch,
    sec_retrieval_configuration,
):
    user = UserTable(
        username="combined-pilot",
        email="pilot@example.com",
        hashed_password=hash_password("pilot-password"),
        is_trial=True,
        must_change_password=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=2))
    await get_session.commit()
    user_id = user.id
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(
        admission, "load_trial_baseline", lambda: sec_retrieval_configuration
    )
    dispatch = AsyncMock(return_value=object())
    monkeypatch.setattr(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", dispatch
    )
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(api_router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_object_storage] = lambda: AsyncMock()
    payload = sec_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    questions = payload["execution_settings"]["question_set"]
    questions.pop("content_digest")
    questions["questions"] = questions["questions"][:2]
    content = yaml.safe_dump(payload)
    headers = {"Origin": "https://pilot.test", "Idempotency-Key": str(uuid4())}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://pilot.test"
    ) as client:
        login = await client.post(
            "/auth/session",
            headers={"Origin": "https://pilot.test"},
            data={"username": user.username, "password": "pilot-password"},
        )
        assert login.status_code == 200
        first = await client.post(
            "/analyze",
            headers=headers,
            data={"ticker": "AAPL"},
            files={"sec_retrieval_configuration": ("private.yaml", content)},
        )
        assert first.status_code == 200
        monkeypatch.setattr(settings, "trial_max_questions", 1)
        monkeypatch.setattr(settings, "trial_max_configuration_bytes", 1)
        replay = await client.post(
            "/analyze",
            headers=headers,
            data={"ticker": "AAPL"},
            files={"sec_retrieval_configuration": ("private.yaml", content)},
        )
        assert replay.status_code == 200
        assert replay.json()["research_job_id"] == first.json()["research_job_id"]
        fresh = await client.post(
            "/analyze",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            data={"ticker": "AAPL"},
            files={"sec_retrieval_configuration": ("private.yaml", content)},
        )
        assert fresh.status_code == 422
    allowance = await ResearchAllowanceRepository(get_session).get(user_id)
    assert (allowance.runs_consumed, allowance.remaining) == (1, 1)
    dispatch.assert_awaited_once()
