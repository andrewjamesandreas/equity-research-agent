"""Writer proposals select figures from a saved financial publication."""

from uuid import UUID

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.domain.financial_analysis.income import analyze_income_history
from app.domain.standardized_facts.metrics import FinancialFactKind
from app.external_apis.adapters.resolver import ProviderResolver
from app.domain.financial_analysis_sets import evidence_locators
from app.domain.financial_payloads import ProviderIdentity
from app.services.research_jobs.research_memo.writer import (
    run_memo_writer,
)
from app.services.research_jobs.research_memo.request import preloaded_sec_excerpts
from app.services.research_jobs.reports import FinancialChartSchema
from app.services.research_jobs.research_memo.charts import (
    MemoChartSpec,
    parse_chart_specs,
    resolve_memo_charts,
    verify_resolved_charts,
)
from app.services.research_jobs.research_memo.execution_limits import MemoExecutionError
from app.services.research_jobs.research_memo.inputs import (
    assemble_financial_memo_input,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
import memo_run_fixtures
import test_research_memo_inputs as saved_inputs

complete_set = saved_inputs.complete_set
financial_set = saved_inputs.financial_set
financial_input = saved_inputs.financial_input
synthetic_run = memo_run_fixtures.synthetic_run

MARKER = "[[chart:cash-vs-earnings]]"
PROSE = "Cash generation overtook earnings in FY 2026." + "\n\n" + MARKER


@pytest.fixture
def published(financial_set):
    """Prepare two periods using the AAPL cash-flow figures in the ticket."""
    content = financial_set.content
    payloads = []
    for payload in content.sources.payloads:
        if payload.dataset == "quote":
            payloads.append(payload)
            continue
        data = []
        for year, end, earnings, free_cash in (
            (2025, "2025-09-27", 112010000000, 98767000000),
            (2026, "2026-09-26", 132175000000, 136056000000),
        ):
            row = {
                "symbol": "AAPL",
                "date": end,
                "filingDate": f"{year}-11-03",
                "fiscalYear": str(year),
                "period": "FY",
                "reportedCurrency": "USD",
                "netIncome": earnings,
                "revenue": 416161000000 if year == 2025 else 478834000000,
            }
            if payload.dataset == "cash-flow-statement":
                row.update(
                    freeCashFlow=free_cash,
                    capitalExpenditure=-9721000000 if year == 2025 else 0,
                )
            data.append(row)
        payloads.append(
            payload.model_copy(
                update={
                    "request_params": {
                        "symbol": "AAPL",
                        "period": "annual",
                        "limit": 2,
                    },
                    "raw_data": data,
                }
            )
        )
    drafts = tuple(
        ProviderResolver.for_payloads(ProviderIdentity.FMP).interpret_memo_statements(
            payloads[:3]
        )
    )
    preparation = content.preparation
    content = content.model_copy(
        update={
            "sources": content.sources.model_copy(update={"payloads": tuple(payloads)}),
            "preparation": preparation.model_copy(
                update={
                    "inputs": preparation.inputs.model_copy(
                        update={"financial_drafts": drafts}
                    )
                }
            ),
            "calculations": analyze_income_history(drafts),
        }
    )
    return financial_set.model_copy(
        update={
            "references": evidence_locators(financial_set.id, content),
            "content": content,
        }
    )


@pytest.fixture
def spec(published):
    cash_flows = tuple(
        ref.id
        for ref in published.references
        if ref.kind == "statement"
        and published.content.preparation.inputs.financial_drafts[ref.position].kind
        == FinancialFactKind.CASH_FLOW
    )
    return MemoChartSpec(
        id="cash-vs-earnings",
        type="line",
        caption="Cash generation overtook earnings in FY 2026.",
        metrics=("net_income", "free_cash_flow"),
        evidence_ids=cash_flows,
    )


@pytest.mark.parametrize("outcome", ["full", "clip", "no_prose", "chartless_too_large"])
async def test_chart_submission_uses_one_request_and_preserves_the_prose_within_budget(
    synthetic_run, published, spec, outcome
):
    run, sec = synthetic_run
    inputs = assemble_financial_memo_input(
        run.inputs.assessment_input, published, financial_analysis_set_id=published.id
    )
    config = initial_financial_configuration()
    calls = []
    text = (
        MARKER
        if outcome == "no_prose"
        else PROSE + "\n\nUncertain. [[passage:Q1.E1-S1]]\n\n[[chart:wrong]]"
    )
    response = {
        "research_memo": text,
        "assumptions": [],
        "ranked_research_backlog": [],
        "charts": [
            spec.model_dump(mode="json"),
            {"id": "wrong", "type": "bogus", "values": [999]},
        ],
    }
    if outcome == "chartless_too_large":
        # A recovered v7 memo without charts or coverage: the raw response fits
        # the cap, but resolving its SEC label to a passage ID does not.
        response.update(research_memo="Uncertain. [[passage:Q1.E1-S1]]", charts=[])
    if outcome in {"clip", "chartless_too_large"}:
        policy = config.model_dump(exclude={"content_digest"})
        policy["execution_limits"]["max_output_bytes"] = (
            560 if outcome == "clip" else 120
        )
        config = type(config).model_validate(policy)

    def respond(messages, info):
        calls.append(info)
        (tool,) = info.output_tools
        definition = tool.parameters_json_schema
        assert "charts" in definition["properties"]
        assert set(definition["$defs"]["MemoChartSpec"]["properties"]) == {
            "id",
            "type",
            "caption",
            "metrics",
            "evidence_ids",
        }
        return ModelResponse(parts=[ToolCallPart(tool.name, response)])

    call = run_memo_writer(
        inputs=inputs,
        configuration=config,
        load_sec_excerpts=preloaded_sec_excerpts(sec),
        model=FunctionModel(respond),
    )
    if outcome in {"no_prose", "chartless_too_large"}:
        with pytest.raises(MemoExecutionError) as rejected:
            await call
        assert rejected.value.failure.failure_type == (
            "invalid_output" if outcome == "no_prose" else "output_too_large"
        )
        return
    result = await call
    assert len(calls) == 1 and not calls[0].function_tools
    assert "wrong" not in result.output.research_memo
    assert (
        f"[[passage:{sec.passage_id_by_label['Q1.E1-S1']}]]"
        in result.output.research_memo
    )
    if outcome == "clip":
        assert result.output.charts == ()
        assert MARKER not in result.output.research_memo
        return
    (chart,) = result.output.charts
    assert (chart.unit, chart.currency) == ("currency", "USD")
    assert [
        [(p.period, p.period_end.isoformat(), p.value) for p in series.points]
        for series in chart.series
    ] == [
        [
            ("FY 2025", "2025-09-27", 112010000000),
            ("FY 2026", "2026-09-26", 132175000000),
        ],
        [
            ("FY 2025", "2025-09-27", 98767000000),
            ("FY 2026", "2026-09-26", 136056000000),
        ],
    ]
    assert set(p.evidence_id for s in chart.series for p in s.points) == set(
        spec.evidence_ids
    )
    verify_resolved_charts((chart,), published, result.output.research_memo)


def test_grouped_bar_uses_saved_zero_and_negative_amounts(published, spec):
    proposal = spec.model_copy(
        update={"type": "grouped_bar", "metrics": ("capital_expenditure",)}
    )
    text, (chart,) = resolve_memo_charts(PROSE, (proposal,), published)
    assert text == PROSE
    assert [p.value for p in chart.series[0].points] == [-9721000000, 0]
    tampered = chart.series[0].points[0].model_copy(update={"value": 99})
    changed = chart.model_copy(
        update={
            "series": (
                chart.series[0].model_copy(
                    update={"points": (tampered, *chart.series[0].points[1:])}
                ),
            )
        }
    )
    with pytest.raises(ValueError, match="differ"):
        verify_resolved_charts((changed,), published, text)


@pytest.mark.parametrize(
    "failure",
    [
        "foreign",
        "incomplete_grid",
        "currency",
        "period",
        "ambiguous",
        "quote",
        "duplicate_id",
        "duplicate_marker",
    ],
)
def test_unverifiable_charts_leave_prose_available(published, spec, failure):
    text = PROSE
    specs = (spec,)
    if failure in ("foreign", "quote", "ambiguous"):
        extra = {
            "foreign": UUID(int=99),
            "quote": next(r.id for r in published.references if r.kind == "quote"),
            "ambiguous": next(
                r.id
                for r in published.references
                if r.kind == "statement" and r.id not in spec.evidence_ids
            ),
        }[failure]
        specs = (spec.model_copy(update={"evidence_ids": (*spec.evidence_ids, extra)}),)
    elif failure in ("incomplete_grid", "currency", "period"):
        index = next(
            r.position for r in published.references if r.id == spec.evidence_ids[0]
        )
        inputs = published.content.preparation.inputs
        drafts = list(inputs.financial_drafts)
        fact = drafts[index]
        changes = (
            {"key_line_items": {"net_income": 1}}
            if failure == "incomplete_grid"
            else {"currency": "EUR"}
            if failure == "currency"
            else {"period_basis": None}
        )
        drafts[index] = fact.model_copy(update=changes)
        inputs = inputs.model_copy(update={"financial_drafts": tuple(drafts)})
        preparation = published.content.preparation.model_copy(
            update={"inputs": inputs}
        )
        published = published.model_copy(
            update={
                "content": published.content.model_copy(
                    update={"preparation": preparation}
                )
            }
        )
    elif failure == "duplicate_id":
        specs = (spec, spec)
    else:
        text += "\n\n" + MARKER
    cleaned, charts = resolve_memo_charts(text, specs, published)
    assert cleaned.strip() == PROSE.splitlines()[0]
    assert charts == ()


def test_only_standalone_markdown_paragraphs_can_display_charts(published, spec):
    literal = [
        "An inline example " + MARKER + " beside the claim.",
        "`" + MARKER + "`",
        "> " + MARKER,
        "- " + MARKER,
        "```text\n" + MARKER + "\n```",
        "| Recorded syntax |\n| --- |\n| " + MARKER + " |",
        "[See a chart](/examples/" + MARKER + ")",
        "<!--\n\n" + MARKER + "\n\n-->",
    ]
    body = "\n\n".join(literal)
    text = body + "\n\n[[chart:broken\n\n" + MARKER
    cleaned, (chart,) = resolve_memo_charts(text, (spec,), published)
    assert cleaned == body + "\n\n\n" + MARKER
    assert chart.id == spec.id
    reference = MARKER + "\n\n[chart:cash-vs-earnings]: https://example.com"
    assert resolve_memo_charts(reference, (spec,), published) == (reference, ())


def test_malformed_or_excess_proposals_do_not_hide_unambiguous_siblings(spec):
    entry = spec.model_dump(mode="json")
    good = [{**entry, "id": f"plot-{i}"} for i in range(9)]
    assert [s.id for s in parse_chart_specs([entry, *good, {"id": spec.id}])] == [
        f"plot-{i}" for i in range(8)
    ]
    assert not parse_chart_specs({"charts": entry})


def test_chart_of_saved_net_margins_uses_published_ratios_and_their_periods(
    published, spec
):
    metric = "net_income.margin.v1"
    results = {
        r.id: published.content.calculations[r.position]
        for r in published.references
        if r.kind == "calculation"
        and published.content.calculations[r.position].formula_id == metric
    }
    proposal = spec.model_copy(
        update={"metrics": (metric,), "evidence_ids": tuple(results)}
    )
    _, (chart,) = resolve_memo_charts(PROSE, (proposal,), published)
    assert (chart.unit, chart.currency) == ("fraction", None)
    assert [p.period for p in chart.series[0].points] == ["FY 2025", "FY 2026"]
    assert all(p.value == results[p.evidence_id].value for p in chart.series[0].points)
    assert all(0 < p.value < 1 for p in chart.series[0].points)


def test_chart_response_resolves_fraction_and_multiple_and_rejects_mixed_axes(
    published, spec
):
    margin = "net_income.margin.v1"
    ratio = "liquidity.current_ratio.v1"
    calculations = tuple(
        result.model_copy(update={"formula_id": formula, "value": 2.0})
        for result in published.content.calculations
        if result.formula_id == margin
        for formula in (margin, ratio)
    )
    content = published.content.model_copy(update={"calculations": calculations})
    publication = published.model_copy(
        update={
            "content": content,
            "references": evidence_locators(published.id, content),
        }
    )
    evidence_ids = {
        metric: tuple(
            ref.id
            for ref in publication.references
            if ref.kind == "calculation"
            and calculations[ref.position].formula_id == metric
        )
        for metric in (margin, ratio)
    }

    for metric, display_unit in ((margin, "percent"), (ratio, "multiple")):
        proposal = spec.model_copy(
            update={"metrics": (metric,), "evidence_ids": evidence_ids[metric]}
        )
        _, (chart,) = resolve_memo_charts(PROSE, (proposal,), publication)
        response = FinancialChartSchema.model_validate(chart, from_attributes=True)
        assert response.model_dump()["display_unit"] == display_unit
        assert response.unit == "fraction"
        assert {point.value for point in response.series[0].points} == {2.0}

    mixed = spec.model_copy(
        update={
            "metrics": (margin, ratio),
            "evidence_ids": (*evidence_ids[margin], *evidence_ids[ratio]),
        }
    )
    clean, charts = resolve_memo_charts(PROSE, (mixed,), publication)
    assert charts == ()
    assert clean.strip() == PROSE.splitlines()[0]


async def test_single_request_writer_rejects_a_lookup_sent_with_its_submission(
    synthetic_run, published
):
    run, sec = synthetic_run
    inputs = assemble_financial_memo_input(
        run.inputs.assessment_input, published, financial_analysis_set_id=published.id
    )
    calls = []

    def respond(messages, info):
        calls.append(info)
        submission = {
            "research_memo": "Revenue grew. [[passage:Q1.E1-S1]]",
            "assumptions": [],
            "ranked_research_backlog": [],
        }
        lookup = {"reference_id": str(published.references[0].id)}
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, submission),
                ToolCallPart("get_financial_evidence", lookup),
            ]
        )

    with pytest.raises(MemoExecutionError) as rejected:
        await run_memo_writer(
            inputs=inputs,
            configuration=initial_financial_configuration(),
            load_sec_excerpts=preloaded_sec_excerpts(sec),
            model=FunctionModel(respond),
        )
    assert rejected.value.failure.failure_type == "invalid_output"
    assert len(calls) == 1 and not calls[0].function_tools
