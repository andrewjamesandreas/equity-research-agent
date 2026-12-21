import httpx
import pytest

from app.config.settings import settings
from app.external_apis.adapters.sec_edgar.http_client import (
    SecEdgarHttpClient,
    SecUserAgentNotConfiguredError,
)


async def test_sec_requests_send_the_configured_user_agent(monkeypatch):
    monkeypatch.setattr(settings, "sec_user_agent", "Research Bot ops@example.com")
    sent_user_agents: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent_user_agents.append(request.headers["User-Agent"])
        return httpx.Response(200)

    async with SecEdgarHttpClient(transport=httpx.MockTransport(record)) as client:
        await client.get("https://www.sec.gov/files/company_tickers.json")

    assert sent_user_agents == ["Research Bot ops@example.com"]


@pytest.mark.parametrize("user_agent", [None, "", "   "])
def test_sec_client_refuses_to_start_without_a_configured_user_agent(
    monkeypatch, user_agent
):
    monkeypatch.setattr(settings, "sec_user_agent", user_agent)

    with pytest.raises(SecUserAgentNotConfiguredError, match="SEC_USER_AGENT"):
        SecEdgarHttpClient()
