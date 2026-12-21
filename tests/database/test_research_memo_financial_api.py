"""Owned memo HTTP reads using real saved SEC and financial publications."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.endpoints.research_jobs import router
from app.api.auth import get_current_user
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.runs import (
    MemoPublication,
    ResearchMemoFailure,
)
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    Status,
)
from database.session import get_db

import financial_memo_fixtures as memo_fixtures
import test_research_memo_financial_inputs as owned_inputs
from test_research_memo_financial_persistence import repository

selected = owned_inputs.selected
completed_batch = owned_inputs.completed_batch
set_repository = owned_inputs.set_repository
valid_research_job_id = owned_inputs.valid_research_job_id
publications = owned_inputs.publications
research_job_workflow_version = memo_fixtures.research_job_workflow_version
assessment_configuration = memo_fixtures.assessment_configuration

pytestmark = pytest.mark.parametrize("get_session", ["committed"], indirect=True)
recovery_input = pytest.mark.parametrize("published_input", ["recovery"], indirect=True)


@pytest.fixture
async def memo_api(publications, request):
    """Claim a financial run, or save a completed ``filings_only`` memo.

    The fifth value is the claim, or the saved filings-only memo.
    """
    scope, _, financial, sessions = publications
    scenario = getattr(request, "param", "financial")
    async with sessions() as session, session.begin():
        memos = repository(session, sessions)
        if scenario == "filings_only":
            claimed = await memo_fixtures.save_filings_only_memo(session, publications)
        else:
            claimed = await memos.ensure_and_claim_run(
                **scope, configuration_factory=initial_financial_configuration
            )
        owner = await session.get(UserTable, scope["user_id"])

    async def database():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_db] = database
    return app, scope, financial, sessions, claimed


async def publish(sessions, scope, claimed, output):
    async with sessions() as session, session.begin():
        return await repository(session, sessions).publish(
            scope["research_job_id"],
            scope["user_id"],
            claimed.run.id,
            publication=MemoPublication.for_run(claimed.run, output),
            claim_token=claimed.claim.token,
        )


async def complete_job(sessions, job_id):
    async with sessions() as session, session.begin():
        (await session.get(ResearchJob, job_id)).status = Status.COMPLETED


def assert_questions_match(questions, assessments):
    assert [q["assessment_id"] for q in questions] == [
        str(a.assessment_id) for a in assessments
    ]
    assert [q["answer"] for q in questions] == [a.answer for a in assessments]
    assert questions[0]["question"] == {
        "research_question": assessments[0].question.research_question,
        "category": assessments[0].question.category,
    }


@recovery_input
async def test_owned_financial_memo_returns_saved_references_and_owned_question_evidence(
    memo_api, subtests
):
    app, scope, financial, sessions, claimed = memo_api
    job_id = scope["research_job_id"]
    memo_path = f"/research-jobs/{job_id}/memo"
    questions_path = f"/research-jobs/{job_id}/questions"
    passage = next(iter(claimed.run.inputs.allowed_passages.values()))
    citation_path = f"{questions_path}/citations/{passage.passage_id}"
    references = [
        next(item.id for item in financial.references if item.kind == kind)
        for kind in ("statement", "quote", "ttm")
    ]
    references.append(
        next(
            item.id
            for item in financial.references
            if item.kind == "calculation"
            and financial.content.calculations[item.position].formula_id
            == "liquidity.current_ratio.v1"
        )
    )
    references.append(
        next(
            item.id
            for item in financial.references
            if item.kind == "peer_metric"
            and financial.content.peer_comparison.metrics[item.position].metric
            == "return_on_equity"
        )
    )
    output = ResearchMemoOutput(
        research_memo=(
            f"Reported business [[passage:{passage.passage_id}]]. "
            + " ".join(f"[[financial:{item}]]" for item in references)
        ),
        assumptions=[
            {
                "premise": "Margins persist.",
                "basis": f"Saved history [[financial:{references[0]}]]",
                "uncertainty": "Only one quarter is available.",
                "implications": "Future margins may differ.",
            }
        ],
        ranked_research_backlog=[
            {
                "question": "Are the peers economically comparable?",
                "impact": "high",
                "uncertainty": "high",
                "rationale": "Provider membership is a starting point.",
                "evidence_needed": "Segment and margin disclosures.",
                "possible_implications": "May change relative valuation.",
            }
        ],
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        with subtests.test("question evidence is unavailable before publication"):
            assert (await client.get(questions_path)).status_code == 404
            assert (await client.get(citation_path)).status_code == 404

        saved = await publish(sessions, scope, claimed, output)
        response = await client.get(memo_path)
        with subtests.test("completed job exposes ordered questions and citations"):
            questions = await client.get(questions_path)
            assert questions.status_code == 200
            assert_questions_match(
                questions.json(), claimed.run.inputs.assessment_input.assessments
            )
            citation = await client.get(citation_path)
            assert citation.json() == passage.model_dump(mode="json")
            unknown = f"{questions_path}/citations/{uuid4()}"
            assert (await client.get(unknown)).status_code == 404

        with subtests.test("another user cannot read the memo or its evidence"):
            app.dependency_overrides[get_current_user] = lambda: UserTable(id=uuid4())
            for path in (memo_path, questions_path, citation_path):
                denied = await client.get(path)
                assert denied.status_code == 404

    assert response.status_code == 200
    body = response.json()
    assert body["memo_id"] == str(saved.id)
    assert body["research_job_id"] == str(job_id)
    assert body["assessment_set_id"] == str(scope["assessment_set_id"])
    assert body["assessment_batch_id"] == str(scope["batch_id"])
    for field, value in output.model_dump(mode="json").items():
        assert body[field] == value
    assert body["cited_passages"] == [passage.model_dump(mode="json")]
    evidence = body["cited_financial_evidence"]
    assert [
        {key: value for key, value in item.items() if key != "display_units"}
        for item in evidence
    ] == [
        financial.resolve_evidence(item).model_dump(mode="json") for item in references
    ]
    statement, quote, ttm, ratio, peer = evidence
    assert statement["display_units"]["currency"]["revenue"] == "currency"
    assert quote["display_units"]["currency_per_share"]["market_price"] == (
        "currency_per_share"
    )
    assert ttm["display_units"]["ratio"]["return_on_equity"] == "percent"
    assert ratio["observation"]["unit"] == "fraction"
    assert ratio["observation"]["value"] == 2
    assert ratio["display_units"]["fraction"]["liquidity.current_ratio.v1"] == (
        "multiple"
    )
    assert ratio["display_units"]["currency"]["total_current_assets"] == "currency"
    assert peer["display_units"]["ratio"]["return_on_equity"] == "percent"
    assert body["financial_analysis"] == financial.model_dump(mode="json")
    comparison = body["financial_analysis"]["content"]["peer_comparison"]
    assert len(comparison["metrics"]) == 42
    roe = next(
        item for item in comparison["metrics"] if item["metric"] == "return_on_equity"
    )
    assert roe["median"] == 0.3
    assert roe["included_symbols"] == ["MSFT", "GOOG", "META"]
    assert body["cited_financial_evidence"][3]["observation"]["inputs"]
    assert body["cited_financial_evidence"][3]["observation"]["formula_id"]
    assert body["cited_financial_evidence"][0]["sources"]["payloads"][0]["observed_at"]


@recovery_input
async def test_unpublished_financial_memo_and_failure_diagnostics_are_unavailable(
    memo_api, subtests
):
    app, scope, _, sessions, claimed = memo_api
    path = f"/research-jobs/{scope['research_job_id']}/memo"
    unavailable = {"detail": "Research job result not found"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        with subtests.test("pending"):
            response = await client.get(path)
            assert response.status_code == 404
            assert response.json() == unavailable

        async with sessions() as session, session.begin():
            await repository(session, sessions).record_failure(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                failure=ResearchMemoFailure(
                    failure_type="provider_failure",
                    error_type="ProviderError",
                    message="Private provider diagnostics.",
                    occurred_at=datetime.now(timezone.utc),
                ),
                claim_token=claimed.claim.token,
            )
        with subtests.test("failed"):
            response = await client.get(path)
            assert response.status_code == 404
            assert response.json() == unavailable


@recovery_input
@pytest.mark.parametrize("memo_api", ["filings_only"], indirect=True)
async def test_saved_filings_only_memo_exposes_owned_ordered_questions_after_completion(
    memo_api,
):
    """Saved SEC-only snapshots keep their questions at the top level."""
    app, scope, _, sessions, saved = memo_api
    job_id = scope["research_job_id"]
    source = next(iter(saved.inputs.allowed_passages.values()))
    base = f"/research-jobs/{job_id}/questions"
    citation = f"{base}/citations/{source.passage_id}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(f"/research-jobs/{job_id}/memo")).status_code == 200
        assert (await client.get(base)).status_code == 404
        await complete_job(sessions, job_id)

        response = await client.get(base)
        assert response.status_code == 200
        assert_questions_match(response.json(), saved.inputs.assessments)
        assert (await client.get(citation)).json() == source.model_dump(mode="json")
        app.dependency_overrides[get_current_user] = lambda: UserTable(id=uuid4())
        for path in (base, citation):
            assert (await client.get(path)).status_code == 404
