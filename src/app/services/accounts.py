"""Account credentials: passwords, logins, browser sessions and operator resets.

Each public coroutine that changes account state commits its own transaction.
Login, password changes and resets serialise on the locked user row.
"""

import asyncio
import secrets
import uuid
from dataclasses import dataclass, field

from pwdlib import PasswordHash
from sqlalchemy import ColumnElement, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database.accounts.models import UserTable
from database.crud.accounts import BrowserSessionRepository, UserRepository
from database.research_jobs.models import UserRunQuota

_PASSWORD_HASH = PasswordHash.recommended()


class InvalidCredentialsError(Exception):
    """The username is unknown, the account inactive or the password wrong."""


class CredentialsRevokedError(Exception):
    """The account was deactivated or reset after the caller authenticated."""


class InvalidCurrentPasswordError(Exception):
    """The supplied current password did not match the stored hash."""


class AccountExistsError(Exception):
    """The username or email already belongs to an account."""


class AccountNotFoundError(LookupError):
    """The selected account does not exist."""

    def __init__(self) -> None:
        super().__init__("Account does not exist")


@dataclass(frozen=True)
class TemporaryCredentials:
    """One-time credentials released only to the trusted operator after commit."""

    username: str
    temporary_password: str = field(repr=False)


def hash_password(password: str) -> str:
    return _PASSWORD_HASH.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return _PASSWORD_HASH.verify(password, hashed_password)


async def log_in(db: AsyncSession, *, username: str, password: str) -> UserTable:
    """Authenticate an active account; raise `InvalidCredentialsError` otherwise."""
    user = await _authenticate(db, username=username, password=password)
    await db.commit()
    return user


async def open_browser_session(
    db: AsyncSession, *, username: str, password: str, replacing: str | None
) -> tuple[UserTable, str]:
    """Authenticate, revoke the replaced cookie and commit a new session cookie."""
    user = await _authenticate(db, username=username, password=password)
    sessions = BrowserSessionRepository(db)
    if replacing:
        await sessions.revoke(replacing)
    cookie = await sessions.create(user)
    await db.commit()
    return user, cookie


async def browser_session_user(db: AsyncSession, cookie: str) -> UserTable | None:
    """Return the active account of an unexpired, unrevoked browser session."""
    return await BrowserSessionRepository(db).get_user(cookie)


async def close_browser_session(db: AsyncSession, cookie: str) -> None:
    """Revoke a browser session, even an expired one."""
    await BrowserSessionRepository(db).revoke(cookie)
    await db.commit()


async def bearer_token_user(
    db: AsyncSession, user_id: uuid.UUID, credential_version: int
) -> UserTable | None:
    """Return the active account whose credentials the token's version still matches."""
    user = await UserRepository(db).get_by_id(user_id)
    if (
        user is None
        or not user.is_account_active
        or credential_version != user.credential_version
    ):
        return None
    return user


async def register(
    db: AsyncSession, *, username: str, email: str, password: str
) -> UserTable:
    """Commit a self-registered account; raise `AccountExistsError` on a duplicate."""
    user = UserTable(
        username=username,
        email=email,
        hashed_password=hash_password(password),
        must_change_password=False,
    )
    try:
        await UserRepository(db).create(user)
        await db.commit()
        await db.refresh(user)
    except IntegrityError as exc:
        await db.rollback()
        raise AccountExistsError() from exc
    return user


async def change_password(
    db: AsyncSession, user: UserTable, *, current_password: str, new_password: str
) -> None:
    """Commit a new password and clear any required change.

    Raises `CredentialsRevokedError` if a reset or deactivation committed after
    `user` was loaded, so an older in-flight change cannot undo a reset.
    """
    version = user.credential_version
    locked = await _locked_user(db, UserTable.id == user.id)
    if (
        locked is None
        or not locked.is_account_active
        or locked.credential_version != version
    ):
        raise CredentialsRevokedError()
    if not verify_password(current_password, locked.hashed_password):
        raise InvalidCurrentPasswordError()

    user.hashed_password = hash_password(new_password)
    user.must_change_password = False
    await db.commit()


async def reset_account_password(
    db: AsyncSession, *, username: str
) -> TemporaryCredentials:
    """Commit a temporary password, forced change, and revocation atomically.

    The caller supplies a fresh session. Hashing runs before acquiring the user
    lock shared with login and password changes. Account identity, activity,
    entitlement, research, and allowance are not modified.
    """
    temporary_password = secrets.token_hex(32)
    hashed_password = await asyncio.to_thread(hash_password, temporary_password)
    try:
        user = await _locked_user(db, UserTable.username == username)
        if user is None:
            raise AccountNotFoundError()
        account_username = user.username
        user.hashed_password = hashed_password
        user.must_change_password = True
        await BrowserSessionRepository(db).revoke_all_credentials(user.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return TemporaryCredentials(
        username=account_username, temporary_password=temporary_password
    )


async def provision_trial_user(db: AsyncSession) -> TemporaryCredentials:
    """Commit a closed-beta user and its initial two-run quota atomically."""
    identifier = secrets.token_hex(12)
    temporary_password = secrets.token_hex(32)
    user = UserTable(
        username=f"trial_{identifier}",
        email=f"trial_{identifier}@example.com",
        hashed_password=hash_password(temporary_password),
        must_change_password=True,
        is_trial=True,
    )

    try:
        await UserRepository(db).create(user)
        db.add(UserRunQuota(user_id=user.id, run_limit=2))
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return TemporaryCredentials(
        username=user.username, temporary_password=temporary_password
    )


async def _authenticate(db: AsyncSession, *, username: str, password: str) -> UserTable:
    """Lock and return an active account whose password matches."""
    user = await _locked_user(db, UserTable.username == username)
    if (
        user is None
        or not user.is_account_active
        or not verify_password(password, user.hashed_password)
    ):
        raise InvalidCredentialsError()
    return user


async def _locked_user(
    db: AsyncSession, condition: ColumnElement[bool]
) -> UserTable | None:
    """Lock the matching user row and refresh it from the database."""
    return await db.scalar(
        select(UserTable)
        .where(condition)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
