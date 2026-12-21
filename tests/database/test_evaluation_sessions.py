"""Check that evaluation database sessions bound statement and lock waits."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config.settings import settings
from evaluation.common import db


async def test_async_evaluation_session_bounds_its_transaction(
    get_engine: AsyncEngine,
) -> None:
    sessions = async_sessionmaker(get_engine, class_=AsyncSession)

    async with db.bounded_session(sessions) as session:
        statement = await session.scalar(text("SHOW statement_timeout"))
        lock = await session.scalar(text("SHOW lock_timeout"))

    assert (statement, lock) == ("4s", "2s")


def test_command_evaluation_session_keeps_its_bounds_after_each_commit(
    postgres_container: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database_url", postgres_container)

    with db.evaluation_session() as session:
        session.commit()
        statement = session.scalar(text("SHOW statement_timeout"))
        lock = session.scalar(text("SHOW lock_timeout"))

    assert (statement, lock) == ("4s", "2s")
