"""Owned financial memo input selection through the memo claim path."""

from uuid import uuid4

import pytest

import financial_memo_fixtures as memo_fixtures

selected = memo_fixtures.selected
completed_batch = memo_fixtures.completed_batch
set_repository = memo_fixtures.set_repository
valid_research_job_id = memo_fixtures.valid_research_job_id
publications = memo_fixtures.publications
financial_run = memo_fixtures.financial_run
research_job_workflow_version = memo_fixtures.research_job_workflow_version

pytestmark = [
    pytest.mark.parametrize("get_session", ["committed"], indirect=True),
]


async def claim(
    publications, supported_versions=memo_fixtures.SUPPORTED_VERSIONS, **changes
):
    scope, _, _, sessions = publications
    async with sessions() as session, session.begin():
        repository = memo_fixtures.repository(session, sessions, supported_versions)
        return await repository.ensure_and_claim_run(
            **{**scope, **changes}, configuration_factory=memo_fixtures.configuration
        )


@pytest.mark.parametrize("published_input", ["recovery"], indirect=True)
@pytest.mark.parametrize("completed_batch", ["seeded"], indirect=True)
async def test_claim_selects_both_publications_and_preserves_complete_upfront_evidence(
    publications, financial_run
):
    _, assessments, _, _ = publications
    _, financial, _, claimed = financial_run
    inputs = claimed.run.inputs

    assert inputs.input_version == "research-memo-input/v2"
    assert inputs.financial_analysis.read_snapshot() == financial
    assert [a.question.question_id for a in inputs.assessment_input.assessments] == [
        "revenue",
        "risk",
        "outlook",
    ]
    assert [a.status for a in inputs.assessment_input.assessments] == [
        "partial",
        "insufficient_evidence",
        "conflicting_evidence",
    ]
    assert inputs.assessment_input.assessments[2].conflicts == (
        assessments.assessments[2].conflicts
    )
    comparison = inputs.financial_analysis.read_snapshot().content.peer_comparison
    assert len(comparison.metrics) == 42
    roe = next(item for item in comparison.metrics if item.metric == "return_on_equity")
    assert roe.median == 0.3
    assert roe.valid_count == 3
    assert "Q2" in inputs.model_dump_json()


@pytest.mark.parametrize(
    "field",
    # Other scope identities are rejected by the input contract's unit tests.
    ["research_job_id", "user_id"],
)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_claim_rejects_foreign_publication_scope(publications, field):
    with pytest.raises(PermissionError):
        await claim(publications, **{field: uuid4()})


@pytest.mark.parametrize(
    "publications", ["missing_assessments", "missing_financial"], indirect=True
)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_claim_requires_both_published_sets(publications):
    with pytest.raises(ValueError, match="requires a published"):
        await claim(publications)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"peer_failure": True, "subject_unavailable": True}], indirect=True
)
async def test_claim_rejects_incompatible_assessment_versions(publications):
    with pytest.raises(ValueError):
        await claim(publications, supported_versions=frozenset())
