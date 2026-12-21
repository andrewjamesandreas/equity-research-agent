"""Shared HTTP transport for SEC EDGAR requests."""

from collections.abc import Mapping

import httpx

from app.config.settings import settings


class SecUserAgentNotConfiguredError(RuntimeError):
    """SEC_USER_AGENT is unset, so SEC EDGAR requests cannot identify a contact."""


class SecEdgarHttpClient:
    """Own an HTTP connection pool configured for SEC EDGAR."""

    def __init__(
        self,
        headers: Mapping[str, str] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            headers={"User-Agent": _configured_user_agent(), **(headers or {})},
            timeout=httpx.Timeout(20.0),
            transport=transport,
        )

    async def __aenter__(self) -> "SecEdgarHttpClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.aclose()

    async def get(self, url: str) -> httpx.Response:
        """Fetch a URL using the configured SEC request metadata."""
        return await self._client.get(url)


def _configured_user_agent() -> str:
    # SEC fair-access rules require a real contact, so never fall back to a placeholder.
    user_agent = (settings.sec_user_agent or "").strip()
    if not user_agent:
        raise SecUserAgentNotConfiguredError(
            "Set SEC_USER_AGENT to an application name and contact email, "
            'for example "Investment Agent ops@example.com", before calling SEC EDGAR.'
        )
    return user_agent
