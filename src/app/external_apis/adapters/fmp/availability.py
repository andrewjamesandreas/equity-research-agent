"""Classify FMP failures without retaining authenticated URLs or response bodies."""

import httpx

from app.domain.financial_acquisitions import FinancialUnavailableReason as Reason


def unavailable_http_reason(error: httpx.HTTPStatusError) -> Reason | None:
    """Recognize bounded failure causes from status and explicit FMP messages."""
    status = error.response.status_code
    if status == 401:
        return Reason.CREDENTIAL_FAILURE
    if status == 429:
        return Reason.PROVIDER_RATE_LIMITED
    if 500 <= status <= 599:
        return Reason.PROVIDER_SERVICE_FAILURE
    if status not in (402, 403, 404):
        return None

    message = _error_message(error.response)
    if status == 404:
        if message.startswith(
            ("symbol not found", "ticker not found", "unknown symbol")
        ):
            return Reason.MISSING_COVERAGE
        return None
    if message.startswith(
        ("invalid api key", "expired api key", "missing api key", "api key expired")
    ):
        return Reason.CREDENTIAL_FAILURE
    if message.startswith(
        (
            "special endpoint",
            "subscription required",
            "this endpoint is not available under your current subscription",
        )
    ):
        return Reason.SUBSCRIPTION_EXCLUDED
    return Reason.ACCESS_DENIED


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        message = body.get("Error Message", body.get("message"))
        if isinstance(message, str):
            return message.strip().casefold()
    return ""


def is_provider_transport_error(error: BaseException) -> bool:
    """Distinguish upstream transport failures from local HTTP client failures."""
    return isinstance(
        error,
        (
            TimeoutError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    ) and not isinstance(error, httpx.PoolTimeout)
