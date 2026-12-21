"""Machine-readable reasons for actionable request refusals."""

from typing import Literal

from fastapi import HTTPException

RejectionReason = Literal[
    "allowance_exhausted",
    "origin_mismatch",
    "password_change_required",
    "stale_defaults",
    "submission_identity_conflict",
    "submissions_paused",
]


class RequestRejection(HTTPException):
    """Preserve the HTTP error response and add an actionable reason header."""

    def __init__(
        self,
        status_code: int,
        *,
        detail: str,
        reason: RejectionReason,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail=detail,
            headers={"Research-Rejection-Reason": reason},
        )
