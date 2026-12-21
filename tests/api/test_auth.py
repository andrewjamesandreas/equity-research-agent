"""Public HTTP authentication behavior."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import jwt
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.endpoints.research_jobs import router as api_router
from app.api.auth import (
    create_access_token,
    router as auth_router,
    SESSION_COOKIE,
)
from app.config.settings import settings
from app.services.accounts import hash_password, provision_trial_user
from database.accounts.models import BrowserSession, UserTable
from database.research_jobs.models import UserRunQuota
from database.crud.accounts import BrowserSessionRepository
from database.session import get_db


@pytest.fixture
def auth_app() -> FastAPI:
    """Build the HTTP app with a stand-in for routes that reject before querying."""
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(api_router)
    app.dependency_overrides[get_db] = lambda: object()
    return app


@pytest.fixture
def authenticated_app(auth_app: FastAPI, get_session) -> FastAPI:
    """Provide a real session for routes that read or persist account state."""
    auth_app.dependency_overrides[get_db] = lambda: get_session
    return auth_app


@pytest.fixture
async def auth_user(get_session) -> tuple[UserTable, str]:
    password = "correct-horse-battery-staple"
    user = UserTable(
        id=uuid.uuid4(),
        username="auth-user",
        email="auth-user@example.com",
        hashed_password=hash_password(password),
        must_change_password=False,
    )
    get_session.add(user)
    await get_session.flush()
    return user, password


@pytest.mark.asyncio
async def test_token_authenticates_an_active_user(authenticated_app, auth_user):
    user, password = auth_user

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        token_response = await client.post(
            "/auth/token", data={"username": user.username, "password": password}
        )
        assert token_response.status_code == 200

        token = token_response.json()["access_token"]
        response = await client.get(
            "/research-jobs", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_registration_persists_a_safe_user_and_rejects_duplicates(
    authenticated_app,
    monkeypatch,
):
    monkeypatch.setattr(settings, "public_registration_enabled", True)
    registration = {
        "username": "new-user",
        "email": "new-user@example.com",
        "password": "correct-horse-battery-staple",
    }
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        created = await client.post("/auth/register", json=registration)
        duplicate = await client.post("/auth/register", json=registration)

    assert created.status_code == 201
    assert created.json()["username"] == registration["username"]
    assert created.json()["email"] == registration["email"]
    assert "id" in created.json()
    assert "hashed_password" not in created.json()
    assert duplicate.status_code == 409


@pytest.mark.asyncio
async def test_protected_endpoint_rejects_missing_or_tampered_tokens(auth_app):
    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        missing_token = await client.get("/research-jobs")
        tampered_token = await client.get(
            "/research-jobs", headers={"Authorization": "Bearer invalid.token.value"}
        )

    assert missing_token.status_code == 401
    assert missing_token.headers["www-authenticate"] == "Bearer"
    assert tampered_token.status_code == 401
    assert tampered_token.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_inactive_user_cannot_receive_or_use_a_token(
    authenticated_app, auth_user
):
    user, password = auth_user

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        token_response = await client.post(
            "/auth/token", data={"username": user.username, "password": password}
        )
        assert token_response.status_code == 200

        user.is_account_active = False
        response = await client.get(
            "/research-jobs",
            headers={
                "Authorization": f"Bearer {token_response.json()['access_token']}"
            },
        )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_public_registration_is_disabled_by_default(auth_app):
    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="https://test"
    ) as client:
        response = await client.post(
            "/auth/register",
            json={
                "username": "outsider",
                "email": "outside@example.com",
                "password": "password-long-enough",
            },
        )
    assert response.status_code == 403


async def test_pre_migration_bearer_token_requires_fresh_login(
    authenticated_app, auth_user
):
    user, _ = auth_user
    legacy = jwt.encode(
        {"sub": str(user.id), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        settings.SECRET_KEY.get_secret_value(),
        settings.ALGORITHM,
    )
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="https://test"
    ) as client:
        response = await client.get(
            "/auth/session", headers={"Authorization": f"Bearer {legacy}"}
        )
    assert response.status_code == 401


async def test_browser_cookie_persists_and_logout_revokes_only_that_session(
    authenticated_app,
    auth_user,
):
    user, password = auth_user
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="https://test"
    ) as client:
        login = await client.post(
            "/auth/session",
            headers={"Origin": "https://test"},
            data={"username": user.username, "password": password},
        )
        cookie = client.cookies.get(SESSION_COOKIE)
        assert login.status_code == 200
        assert login.json() == {
            "id": str(user.id),
            "username": user.username,
            "email": user.email,
            "must_change_password": False,
        }
        flags = login.headers["set-cookie"]
        assert (
            "HttpOnly" in flags
            and "Secure" in flags
            and "SameSite=strict" in flags
            and "Max-Age=86400" in flags
        )
        assert cookie not in login.text
        second = await client.post(
            "/auth/session",
            headers={"Origin": "https://test"},
            data={"username": user.username, "password": password},
        )
        second_cookie = client.cookies.get(SESSION_COOKIE)
        assert second.status_code == 200 and cookie != second_cookie
        assert (await client.get("/research-jobs")).status_code == 200
        assert (
            await client.get(
                "/research-jobs",
                headers={"Authorization": "Bearer invalid.token.value"},
            )
        ).status_code == 401
        async with AsyncClient(
            transport=ASGITransport(app=authenticated_app), base_url="https://test"
        ) as other_browser:
            await other_browser.post(
                "/auth/session",
                headers={"Origin": "https://test"},
                data={"username": user.username, "password": password},
            )
            other_cookie = other_browser.cookies.get(SESSION_COOKIE)
        logout = await client.delete(
            "/auth/session", headers={"Origin": "https://test"}
        )
        assert logout.status_code == 204 and "Max-Age=0" in logout.headers["set-cookie"]
        client.cookies.set(SESSION_COOKIE, second_cookie)
        assert (await client.get("/auth/session")).status_code == 401
        client.cookies.set(SESSION_COOKIE, other_cookie)
        assert (await client.get("/auth/session")).status_code == 200


async def test_browser_login_uses_configured_public_origin_behind_proxy(
    authenticated_app,
    auth_user,
    monkeypatch,
):
    monkeypatch.setattr(settings, "browser_origin", "https://research.example.test")
    user, password = auth_user
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="https://internal"
    ) as client:
        response = await client.post(
            "/auth/session",
            data={"username": user.username, "password": password},
            headers={"Origin": "https://research.example.test"},
        )
    assert response.status_code == 200


@pytest.mark.parametrize("origin", [None, "https://attacker.test", "null"])
async def test_cookie_mutations_require_exact_origin_including_multipart(
    authenticated_app,
    auth_user,
    origin,
):
    user, password = auth_user
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="https://test"
    ) as client:
        credentials = {"username": user.username, "password": password}
        headers = {} if origin is None else {"Origin": origin}
        assert (
            await client.post("/auth/session", data=credentials, headers=headers)
        ).status_code == 403
        await client.post(
            "/auth/session", data=credentials, headers={"Origin": "https://test"}
        )
        rejected = await client.post(
            "/analyze",
            data={"ticker": "AAPL"},
            files={"files": ("x.txt", b"x")},
            headers=headers,
        )
        assert rejected.status_code == 403
        assert rejected.json() == {"detail": "Matching Origin header required"}
        assert rejected.headers["Research-Rejection-Reason"] == "origin_mismatch"
        assert (
            await client.post(
                "/trial/change_password",
                headers=headers,
                json={
                    "old_password": password,
                    "new_password": "replacement-password",
                    "retyped_new_password": "replacement-password",
                },
            )
        ).status_code == 403
        assert (
            await client.delete("/auth/session", headers=headers)
        ).status_code == 403


@pytest.mark.parametrize("failure", ["expired", "inactive", "revoked"])
async def test_browser_session_rejects_unusable_credentials(
    authenticated_app,
    auth_user,
    get_session,
    failure,
):
    user, password = auth_user
    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="https://test"
    ) as client:
        await client.post(
            "/auth/session",
            data={"username": user.username, "password": password},
            headers={"Origin": "https://test"},
        )
        if failure == "expired":
            await get_session.execute(
                update(BrowserSession).values(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                )
            )
        elif failure == "inactive":
            user.is_account_active = False
            await get_session.flush()
        else:
            await BrowserSessionRepository(get_session).revoke_all_credentials(user.id)
        assert (await client.get("/auth/session")).status_code == 401


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
async def test_sessions_and_reset_revocation_survive_new_api_processes(
    get_session,
    auth_user,
):
    user, password = auth_user
    await get_session.commit()
    sessions = async_sessionmaker(get_session.bind.engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    def application():
        app = FastAPI()
        app.include_router(auth_router)
        app.include_router(api_router)
        app.dependency_overrides[get_db] = database
        return app

    async with AsyncClient(
        transport=ASGITransport(app=application()), base_url="https://test"
    ) as client:
        credentials = {"username": user.username, "password": password}
        token = (await client.post("/auth/token", data=credentials)).json()[
            "access_token"
        ]
        await client.post(
            "/auth/session", data=credentials, headers={"Origin": "https://test"}
        )
        cookie = client.cookies.get(SESSION_COOKIE)

    async with AsyncClient(
        transport=ASGITransport(app=application()), base_url="https://test"
    ) as client:
        client.cookies.set(SESSION_COOKIE, cookie)
        assert (await client.get("/research-jobs")).status_code == 200
        async with sessions() as reset:
            await BrowserSessionRepository(reset).revoke_all_credentials(user.id)
            account = await reset.get(UserTable, user.id)
            account.hashed_password = hash_password("temporary-reset-password")
            account.must_change_password = True
            await reset.commit()
        assert (await client.get("/auth/session")).status_code == 401
        assert (
            await client.get(
                "/research-jobs", headers={"Authorization": f"Bearer {token}"}
            )
        ).status_code == 401
        await client.post(
            "/auth/session",
            data={"username": user.username, "password": "temporary-reset-password"},
            headers={"Origin": "https://test"},
        )
        assert (await client.get("/auth/session")).json()[
            "must_change_password"
        ] is True
        assert (await client.get("/research-jobs")).status_code == 403
        changed = await client.post(
            "/trial/change_password",
            headers={"Origin": "https://test"},
            json={
                "old_password": "temporary-reset-password",
                "new_password": "replacement-password",
                "retyped_new_password": "replacement-password",
            },
        )
        assert changed.status_code == 204
        assert (await client.get("/research-jobs")).status_code == 200
        assert (
            await client.get(
                "/research-jobs", headers={"Authorization": f"Bearer {token}"}
            )
        ).status_code == 401
        credentials = {"username": user.username, "password": "replacement-password"}
        fresh_token = (await client.post("/auth/token", data=credentials)).json()[
            "access_token"
        ]
        assert (
            await client.get(
                "/research-jobs", headers={"Authorization": f"Bearer {fresh_token}"}
            )
        ).status_code == 200


@pytest.mark.asyncio
async def test_provisioned_user_must_change_password_before_using_the_application(
    authenticated_app, get_session
):
    credentials = await provision_trial_user(get_session)
    user = (
        await get_session.execute(
            select(UserTable).where(UserTable.username == credentials.username)
        )
    ).scalar_one()
    quota = await get_session.get(UserRunQuota, user.id)

    assert user.hashed_password != credentials.temporary_password
    assert quota is not None
    assert quota.run_limit == 2

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        token_response = await client.post(
            "/auth/token",
            data={
                "username": credentials.username,
                "password": credentials.temporary_password,
            },
        )
        token = token_response.json()["access_token"]
        blocked_response = await client.get(
            "/research-jobs", headers={"Authorization": f"Bearer {token}"}
        )
        password_response = await client.post(
            "/trial/change_password",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "old_password": credentials.temporary_password,
                "new_password": "new-correct-horse-battery-staple",
                "retyped_new_password": "new-correct-horse-battery-staple",
            },
        )
        allowed_response = await client.get(
            "/research-jobs", headers={"Authorization": f"Bearer {token}"}
        )

    assert blocked_response.status_code == 403
    assert blocked_response.json() == {
        "detail": "Password change required before using the application"
    }
    assert (
        blocked_response.headers["Research-Rejection-Reason"]
        == "password_change_required"
    )
    assert password_response.status_code == 204
    assert allowed_response.status_code == 200


@pytest.mark.asyncio
async def test_trial_user_provisioning_is_not_a_public_route():
    app = FastAPI()
    app.include_router(auth_router)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/register/trial-user")

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("is_trial", "has_trial_limits"), [(True, True), (None, True), (False, False)]
)
def test_only_an_explicitly_trusted_account_lifts_trial_limits(
    is_trial, has_trial_limits
):
    user = UserTable(is_trial=is_trial)

    assert user.has_trial_limits is has_trial_limits


@pytest.mark.asyncio
async def test_password_change_reports_client_validation_and_current_password_errors(
    authenticated_app, auth_user
):
    user, password = auth_user
    token = create_access_token(user.id)
    headers = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        mismatch = await client.post(
            "/trial/change_password",
            headers=headers,
            json={
                "old_password": password,
                "new_password": "new-correct-horse-battery-staple",
                "retyped_new_password": "different-correct-horse-battery-staple",
            },
        )
        incorrect_current_password = await client.post(
            "/trial/change_password",
            headers=headers,
            json={
                "old_password": "incorrect-password",
                "new_password": "new-correct-horse-battery-staple",
                "retyped_new_password": "new-correct-horse-battery-staple",
            },
        )

    assert mismatch.status_code == 422
    assert "Passwords do not match" in str(mismatch.json())
    assert incorrect_current_password.status_code == 400
    assert incorrect_current_password.json() == {
        "detail": "Current password is incorrect"
    }


@pytest.mark.asyncio
async def test_protected_endpoint_rejects_an_expired_token(
    authenticated_app, auth_user
):
    user, _ = auth_user
    expired_token = create_access_token(user.id, timedelta(seconds=-1))

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/research-jobs", headers={"Authorization": f"Bearer {expired_token}"}
        )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_protected_endpoint_rejects_a_token_for_a_missing_user(authenticated_app):
    token = create_access_token(uuid.uuid4())

    async with AsyncClient(
        transport=ASGITransport(app=authenticated_app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/research-jobs", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
