"""Database engine, sessions with complete ORM mappings, and transaction ownership.

Repositories in `database.crud` stage changes and never commit; the service, worker
or command that started the operation commits. `commit_after` makes that commit
visible at the call site when a lost claim must also end the transaction.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.config.settings import settings
from database.model_registry import configure_orm_mappings

_logger = logging.getLogger(__name__)


_TEST_DB: str = "sqlite+aiosqlite:///./test.db"
_DATABASE_URL = _TEST_DB if not settings.database_url else settings.database_url

configure_orm_mappings()

_engine = create_async_engine(
    _DATABASE_URL, echo=False, future=True, pool_pre_ping=True, pool_recycle=3600
)

async_session_factory = async_sessionmaker(
    bind=_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI Dependency to provide an AsyncSession.

    Yields:
        An active AsyncSession instance.
    """
    async with async_session_factory() as session:
        try:
            yield session
        except Exception as e:
            _logger.error(f"Exception: {e}\n session roll back")
            await session.rollback()
            raise


@asynccontextmanager
async def commit_after(
    session: AsyncSession, *, also_on: tuple[type[Exception], ...] = ()
) -> AsyncIterator[None]:
    """Commit `session` when the block finishes or raises one of `also_on`.

    Committing before a lost-claim error propagates releases the rows the
    block locked and keeps loaded objects usable. Any other error propagates
    without a commit, leaving the transaction to its owner.

    Args:
        session: The session whose transaction the block stages changes in.
        also_on: Errors after which the staged work is still committed.
    """
    try:
        yield
    except also_on:
        await session.commit()
        raise
    await session.commit()
