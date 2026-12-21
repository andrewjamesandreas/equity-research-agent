"""Exercise the chart writer, publication guards and owned memo read together."""

import json

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.services.research_jobs.research_memo.writer import (
    run_memo_writer,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.runs import MemoPublication
from app.services.research_jobs.research_memo.request import (
    load_sec_projection,
    preloaded_sec_excerpts,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)

import financial_memo_fixtures as fixtures
import test_research_memo_financial_api as owned_api

completed_batch = fixtures.completed_batch
set_repository = fixtures.set_repository
valid_research_job_id = fixtures.valid_research_job_id
publications = fixtures.publications
selected = fixtures.selected
memo_api = owned_api.memo_api
research_job_workflow_version = fixtures.research_job_workflow_version
assessment_configuration = fixtures.assessment_configuration


_AAPL_CASHFLOWS = [
    {
        "symbol": "AAPL",
        "date": period_end,
        "fiscalYear": period_end[:4],
        "period": "FY",
        "reportedCurrency": "USD",
        "filingDate": filing_date,
        "netIncome": net_income,
        "freeCashFlow": free_cash_flow,
    }
    for period_end, filing_date, net_income, free_cash_flow in (
        ("2025-09-27", "2025-10-31", 112_010_000_000, 98_767_000_000),
        ("2026-09-26", "2026-11-03", 132_175_000_000, 136_056_000_000),
    )
]


@pytest.mark.parametrize("get_session", ["committed"], indirect=True)
@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
@pytest.mark.parametrize(
    "selected", [{"annual_cashflows": _AAPL_CASHFLOWS}], indirect=True
)
async def test_owned_memo_reopens_aapl_chart_with_verified_values_and_chart_only_sources(
    memo_api,
):
    app, scope, financial, sessions, claimed = memo_api
    source_ids = {}
    for reference in financial.references:
        if reference.kind == "statement":
            statement = financial.content.preparation.inputs.financial_drafts[
                reference.position
            ]
            if statement.kind == "cash_flow" and statement.period == "FY":
                source_ids[statement.fiscal_year] = reference.id
    caption = "Free cash flow exceeded net income in FY2026."
    report = f"{caption}\n\n[[chart:cash-vs-earnings]]"

    def respond(messages, info):
        assert not info.function_tools
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "research_memo": report,
                        "assumptions": [],
                        "ranked_research_backlog": [],
                        "charts": [
                            {
                                "id": "cash-vs-earnings",
                                "type": "line",
                                "caption": caption,
                                "metrics": ["net_income", "free_cash_flow"],
                                "evidence_ids": [
                                    str(source_ids[2025]),
                                    str(source_ids[2026]),
                                ],
                            }
                        ],
                    },
                )
            ]
        )

    async with sessions() as session:
        sec = await load_sec_projection(
            claimed.run.inputs.assessment_input,
            QuestionAssessmentRepository(session, sessions),
        )
    result = await run_memo_writer(
        inputs=claimed.run.inputs,
        configuration=claimed.run.configuration,
        load_sec_excerpts=preloaded_sec_excerpts(sec),
        model=FunctionModel(respond),
    )
    altered = result.output.model_dump(mode="json")
    altered["charts"][0]["series"][0]["points"][0]["value"] = 1
    async with sessions() as session, session.begin():
        store = fixtures.repository(session, sessions)
        with pytest.raises(ValueError, match="(?i)chart"):
            await store.publish(
                scope["research_job_id"],
                scope["user_id"],
                claimed.run.id,
                publication=MemoPublication.for_run(
                    claimed.run,
                    ResearchMemoOutput.model_validate_json(json.dumps(altered)),
                ),
                claim_token=claimed.claim.token,
            )
        await store.publish(
            scope["research_job_id"],
            scope["user_id"],
            claimed.run.id,
            publication=MemoPublication.for_run(claimed.run, result.output),
            claim_token=claimed.claim.token,
        )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/research-jobs/{scope['research_job_id']}/memo")

    assert response.status_code == 200
    body = response.json()
    assert body["research_memo"] == report
    (chart,) = body["charts"]
    assert chart["id"] == "cash-vs-earnings"
    assert chart["caption"] == caption
    assert chart["unit"] == chart["display_unit"] == "currency"
    assert chart["currency"] == "USD"
    for series in chart["series"]:
        assert [
            (point["period_end"], point["evidence_id"]) for point in series["points"]
        ] == [
            ("2025-09-27", str(source_ids[2025])),
            ("2026-09-26", str(source_ids[2026])),
        ]
    assert {
        series["metric"]: [p["value"] for p in series["points"]]
        for series in chart["series"]
    } == {
        "net_income": [112_010_000_000, 132_175_000_000],
        "free_cash_flow": [98_767_000_000, 136_056_000_000],
    }
    assert [source["id"] for source in body["cited_financial_evidence"]] == [
        str(source_ids[2025]),
        str(source_ids[2026]),
    ]
