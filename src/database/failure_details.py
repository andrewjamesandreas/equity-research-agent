"""Failure details as they may be saved to the database.

Failure details often come from exception text. Provider HTTP errors include the
request URL, so an API key sent as a query parameter would otherwise be saved
with it. FMP sends its key in a header; redaction is the backstop for any other
provider or path. PostgreSQL text columns also reject NUL characters.
"""

import re

_API_KEY_QUERY_PARAMETER = re.compile(r"([?&]api_?key=)[^&#\s'\"]+", re.IGNORECASE)


def failure_detail_for_storage(text: str, *, max_length: int, fallback: str) -> str:
    """Return failure text that is safe to save in a bounded text column.

    NUL characters are removed, API key query parameters such as FMP's `apikey`
    are redacted, surrounding whitespace is trimmed and the result is cut to
    `max_length` characters. Blank text is replaced by `fallback`.
    """
    saved = _API_KEY_QUERY_PARAMETER.sub(r"\1[REDACTED]", text.replace("\x00", ""))
    return saved.strip()[:max_length] or fallback
