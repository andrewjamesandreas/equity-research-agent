"""Shared actual-request limits for one callable financial preparation attempt."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


class ProviderRequestBudgetExceeded(RuntimeError):
    """The saved execution budget prevents another provider request."""


@dataclass
class _AcquisitionAdmission:
    verify: Callable[[], Awaitable[None]]
    started: bool = False


class ProviderRequestBudget:
    """Count actual outbound attempts, including retries, under one semaphore."""

    def __init__(self, *, max_requests: int, max_concurrency: int) -> None:
        self._remaining = max_requests
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._admission: ContextVar[_AcquisitionAdmission | None] = ContextVar(
            "financial_acquisition_admission", default=None
        )

    @contextmanager
    def check_later_attempts(
        self, verify: Callable[[], Awaitable[None]]
    ) -> Iterator[None]:
        """Recheck admission after the category's first already-verified request."""
        token = self._admission.set(_AcquisitionAdmission(verify))
        try:
            yield
        finally:
            self._admission.reset(token)

    @asynccontextmanager
    async def attempt(self) -> AsyncIterator[None]:
        async with self._semaphore:
            admission = self._admission.get()
            if admission is not None and admission.started:
                await admission.verify()
            if self._remaining <= 0:
                raise ProviderRequestBudgetExceeded(
                    "Financial provider request budget exhausted"
                )
            if admission is not None:
                admission.started = True
            self._remaining -= 1
            yield
