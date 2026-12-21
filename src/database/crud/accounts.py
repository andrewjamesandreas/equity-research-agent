"""Repositories for users, browser credentials and account-wide revocation."""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.accounts.models import BrowserSession, UserTable
from database.crud.base import SqlAlchemyBaseRepository


def session_digest(token: str) -> str:
    """Hash a high-entropy cookie before database lookup or storage."""
    return hashlib.sha256(token.encode()).hexdigest()


class UserRepository(SqlAlchemyBaseRepository[UserTable]):
    """Repository for managing users and their identity state."""

    def __init__(self, session: AsyncSession):
        super().__init__(model=UserTable, session=session)

    async def get_by_id(self, user_id: UUID) -> UserTable | None:
        """Fetch user by their unique ID."""
        return await self.get(user_id)


class BrowserSessionRepository:
    """Leave commits to the authentication or reset transaction owner."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, user: UserTable) -> str:
        token = secrets.token_urlsafe(32)
        self.session.add(
            BrowserSession(
                token_digest=session_digest(token),
                user_id=user.id,
                credential_version=user.credential_version,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
            )
        )
        await self.session.flush()
        return token

    async def get_user(self, token: str) -> UserTable | None:
        return await self.session.scalar(
            select(UserTable)
            .join(BrowserSession, BrowserSession.user_id == UserTable.id)
            .where(
                BrowserSession.token_digest == session_digest(token),
                BrowserSession.expires_at > datetime.now(timezone.utc),
                BrowserSession.credential_version == UserTable.credential_version,
                UserTable.is_account_active.is_(True),
            )
            .execution_options(populate_existing=True)
        )

    async def revoke(self, token: str) -> None:
        await self.session.execute(
            delete(BrowserSession).where(
                BrowserSession.token_digest == session_digest(token)
            )
        )

    async def revoke_all_credentials(self, user_id: UUID) -> None:
        """Fence old sessions and JWTs atomically with an operator password reset.

        The user row lock also serialises login and password changes. Never
        reset the version when clearing the mandatory-password-change flag.
        """
        await self.session.execute(
            update(UserTable)
            .where(UserTable.id == user_id)
            .values(credential_version=UserTable.credential_version + 1)
        )
        await self.session.execute(
            delete(BrowserSession).where(BrowserSession.user_id == user_id)
        )
