"""Exercise the detached evaluation command with a synthetic, owned memo run."""

import json
from pathlib import Path

import pytest

from evaluation.research_memo import evaluate
from evaluation.research_memo.inputs import EvaluationTarget

import financial_memo_fixtures as memo_fixtures
from claim_helpers import memo_attempts


selected = memo_fixtures.selected
completed_batch = memo_fixtures.completed_batch
set_repository = memo_fixtures.set_repository
valid_research_job_id = memo_fixtures.valid_research_job_id
publications = memo_fixtures.publications
financial_run = memo_fixtures.financial_run
research_job_workflow_version = memo_fixtures.research_job_workflow_version
assessment_configuration = memo_fixtures.assessment_configuration


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_preflight_reads_owned_run_and_preserves_its_original_attempts(
    financial_run, tmp_path: Path
) -> None:
    """Read a committed test run through the command and compare its saved state."""
    scope, _, sessions, claimed = financial_run
    job_id, owner_id = scope["research_job_id"], scope["user_id"]
    output = tmp_path / "offline.json"

    await evaluate.run_preflight(
        EvaluationTarget(job_id, owner_id, claimed.run.id), output, sessions=sessions
    )

    report = json.loads(output.read_text())
    assert report["status"] == "preflight_passed", report.get("failure")
    assert report["known_usage"]["requests"] == 0
    async with sessions() as session:
        repo = memo_fixtures.repository(session, sessions)
        assert await repo.get_for_research_job(job_id, owner_id) == claimed.run
        attempts = await memo_attempts(session, claimed.run.id)
    assert [attempt.token for attempt in attempts] == [claimed.claim.token]
