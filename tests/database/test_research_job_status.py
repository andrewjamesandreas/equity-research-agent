import re

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from database.research_jobs.models import Status

# Matches `status IN (...)`, `job.status NOT IN (...)` and `job_status NOT IN (...)`.
_STATUS_LIST = re.compile(r"status\s+(?:NOT\s+)?IN\s*\(([^)]*)\)", re.IGNORECASE)


def test_every_status_is_either_active_or_terminal() -> None:
    assert Status.ACTIVE | Status.TERMINAL == frozenset(Status)
    assert Status.ACTIVE.isdisjoint(Status.TERMINAL)


@pytest.mark.parametrize(
    "function_name",
    [
        "guard_complete_assessment_set",
        "guard_financial_analysis_set",
        "guard_financial_availability",
        "guard_research_memo_run",
    ],
)
async def test_trigger_active_status_literal_matches_active_statuses(
    get_engine: AsyncEngine, function_name: str
) -> None:
    async with get_engine.connect() as connection:
        body = await connection.scalar(
            text("SELECT prosrc FROM pg_proc WHERE proname = :name"),
            {"name": function_name},
        )

    literals = [
        frozenset(re.findall(r"'([^']*)'", match.group(1)))
        for match in _STATUS_LIST.finditer(body)
    ]

    assert literals
    assert all(literal == Status.ACTIVE for literal in literals)
