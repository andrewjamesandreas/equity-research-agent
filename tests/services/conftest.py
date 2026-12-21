"""Shared fixtures for service tests."""

import asyncio
import os
from contextlib import asynccontextmanager

import pytest


@pytest.fixture
def observe_task():
    """Cancel and observe a test-owned task even when its phase watchdog fails."""

    @asynccontextmanager
    async def observe(coroutine):
        task = asyncio.create_task(coroutine)
        try:
            yield task
        finally:
            if not task.done():
                task.cancel()
            done, pending = await asyncio.wait({task}, timeout=10)
            assert not pending, "Service task did not stop after cancellation"
            await asyncio.gather(*done, return_exceptions=True)

    return observe


@pytest.fixture
def task_result():
    """Observe completion within a watchdog without waiting for cancellation."""

    async def result(task):
        done, _ = await asyncio.wait({task}, timeout=10)
        assert task in done, "Service task did not complete within the watchdog"
        return task.result()

    return result


@pytest.fixture
def isolated_git_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep disposable repos independent of the invoking hook's Git directory and index."""
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
