"""Database sessions that bound how long an evaluation command waits.

Each statement may run for 4 seconds and wait 2 seconds for a lock on
PostgreSQL, so a stuck query or held lock fails the command instead of stalling
it. Other databases, such as SQLite in tests, run without these limits.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.config.settings import settings
from database.model_registry import configure_orm_mappings

STATEMENT_TIMEOUT = "4000ms"
LOCK_TIMEOUT = "2000ms"
# An asynchronous session also gives up after this many seconds in total.
SESSION_DEADLINE_SECONDS = 5.0

AsyncSessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@asynccontextmanager
async def bounded_session(sessions: AsyncSessionFactory) -> AsyncIterator[AsyncSession]:
    """Open one session whose transaction is bounded by the evaluation timeouts.

    The limits apply to the session's first transaction; commit at the end of
    the block. The whole block, including commit, must finish within
    `SESSION_DEADLINE_SECONDS`.

    Raises:
        TimeoutError: The block did not finish within the deadline.
    """
    async with asyncio.timeout(SESSION_DEADLINE_SECONDS):
        async with sessions() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(
                    text(
                        "SELECT set_config('statement_timeout', :statement, true), "
                        "set_config('lock_timeout', :lock, true)"
                    ),
                    {"statement": STATEMENT_TIMEOUT, "lock": LOCK_TIMEOUT},
                )
            yield session


@contextmanager
def evaluation_session() -> Iterator[Session]:
    """Open a synchronous session on the configured database for a CLI run.

    The limits apply to every transaction, so the session may commit repeatedly.
    """
    configure_orm_mappings()
    url = make_url(settings.database_url)
    connect_args = {}
    if url.get_backend_name() == "postgresql":
        connect_args["options"] = (
            f"-c statement_timeout={STATEMENT_TIMEOUT} -c lock_timeout={LOCK_TIMEOUT}"
        )
    engine = create_engine(url, connect_args=connect_args)
    try:
        with Session(engine, expire_on_commit=False) as session:
            yield session
    finally:
        engine.dispose()
