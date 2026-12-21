"""Offline checks of the detached financial evidence presented to the writer."""

import json
from uuid import UUID

import pytest
from markdown_it import MarkdownIt
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.domain.financial_analysis.peers import compare_peer_ttm
from app.domain.standardized_facts.ttm import SavedTtmFactSnapshot
from app.external_apis.adapters.fmp.ttm import interpret_ttm
from app.domain.financial_acquisitions import SelectedTtmCompany
from app.domain.financial_analysis_sets import evidence_locators
from app.domain.financial_payloads import (
    DurablePeerSetPayload,
    PeerSet,
    SavedPeerSet,
    TtmAcquisitionStatus,
)
from app.services.research_jobs.research_memo.writer import (
    run_memo_writer,
)
from app.services.research_jobs.research_memo.charts import resolve_memo_charts
from app.services.research_jobs.research_memo.evidence_coverage import (
    project_memo_evidence_coverage,
)
from app.services.research_jobs.research_memo.configuration import (
    recover_financial_configuration,
)
from app.services.research_jobs.research_memo.inputs import (
    assemble_financial_memo_input,
    project_financial_evidence,
)
from app.services.research_jobs.research_memo.request import (
    SecProjection,
    preloaded_sec_excerpts,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    EVIDENCE_COVERAGE_PROMPT_VERSION,
)
import test_research_memo_charts as chart_fixtures
import test_research_memo_inputs as saved_inputs

complete_set = saved_inputs.complete_set
financial_set = saved_inputs.financial_set
financial_input = saved_inputs.financial_input
published = chart_fixtures.published
spec = chart_fixtures.spec


def test_saved_financial_projection_pairs_every_observation_with_its_citation(
    financial_input,
):
    """Resolve each displayed fact against the selected publication."""
    snapshot = financial_input.financial_analysis.read_snapshot()

    projection = project_financial_evidence(financial_input)

    entries = projection["observations"]
    assert [entry["reference_id"] for entry in entries] == [
        str(locator.id) for locator in snapshot.references
    ]
    for entry in entries:
        reference = snapshot.resolve_evidence(UUID(entry["reference_id"]))
        assert entry == {
            "reference_id": str(reference.id),
            "citation": f"[[financial:{reference.id}]]",
            "kind": reference.kind,
            "observation": reference.observation.model_dump(mode="json"),
        }
    assert projection["sources"] == snapshot.content.sources.model_dump(mode="json")
    assert projection["gaps"] == ["peer_set_request_failed", "ttm:AAPL:empty_response"]
    assert projection["peer_set"] is None
    assert (
        next(entry for entry in entries if entry["kind"] == "quote")["observation"][
            "market_price"
        ]
        == 123
    )


def with_peer_observations(financial_set, *, subject_fields, peer_fields):
    """Publish a detached comparison for one peer using real eligibility rules."""
    content = financial_set.content
    selections = content.sources.selections
    template = selections.ttm_companies[0].outcome
    companies, drafts, snapshots = [], [], []
    for index, (symbol, fields) in enumerate(
        (("AAPL", subject_fields), ("SONY", peer_fields))
    ):
        raw = template.model_copy(
            update={
                "id": 10 + index,
                "symbol": symbol,
                "request_params": {"symbol": symbol},
                "status": TtmAcquisitionStatus.SUCCESS,
                "raw_data": [{"symbol": symbol, **fields}],
            }
        )
        companies.append(
            SelectedTtmCompany(id=UUID(int=44 + index), symbol=symbol, outcome=raw)
        )
        (draft,) = interpret_ttm(raw)
        drafts.append(draft)
        snapshots.append(
            SavedTtmFactSnapshot(
                id=20 + index,
                research_job_id=financial_set.research_job_id,
                **draft.model_dump(),
            )
        )
    membership = PeerSet(
        subject_symbol="AAPL", request_symbols=("SONY",), exclusions=()
    )
    evidence = DurablePeerSetPayload(
        id=13,
        research_job_id=financial_set.research_job_id,
        provider=template.provider,
        dataset="stock-peers",
        subject_symbol="AAPL",
        request_params={"symbol": "AAPL"},
        observed_at=template.observed_at,
        raw_data=[{"symbol": "SONY"}],
    )
    selections = selections.model_copy(
        update={
            "peer_set_failure": None,
            "peer_set": evidence,
            "ttm_companies": tuple(companies),
        }
    )
    content = content.model_copy(
        update={
            "sources": content.sources.model_copy(update={"selections": selections}),
            "preparation": content.preparation.model_copy(
                update={
                    "selections": selections,
                    "peer_set": membership,
                    "ttm_snapshots": tuple(drafts),
                }
            ),
            "ttm_snapshots": tuple(snapshots),
            "gaps": (),
            "peer_comparison": compare_peer_ttm(
                SavedPeerSet(evidence=evidence, peer_set=membership), snapshots
            ),
        }
    )
    return financial_set.model_copy(
        update={
            "content": content,
            "references": evidence_locators(financial_set.id, content),
        }
    )


@pytest.fixture
def one_peer_input(financial_set, complete_set):
    snapshot = with_peer_observations(
        financial_set,
        subject_fields={"evToSalesTTM": 10.8037},
        peer_fields={"evToSalesTTM": 1.9241},
    )
    return assemble_financial_memo_input(
        saved_inputs.assemble(complete_set),
        snapshot,
        financial_analysis_set_id=snapshot.id,
    )


def test_one_eligible_peer_keeps_exact_multiples_and_unavailable_median(one_peer_input):
    """Retain the Sony comparison and its coverage limitation beside a valid marker."""
    projection = project_financial_evidence(one_peer_input)
    coverage = project_memo_evidence_coverage(
        one_peer_input.assessment_input,
        one_peer_input.financial_analysis.read_snapshot(),
    )

    peer = next(
        entry
        for entry in projection["observations"]
        if entry["kind"] == "peer_metric"
        and entry["observation"]["metric"] == "enterprise_value_to_revenue"
    )
    comparison = peer["observation"]
    assert comparison["included_symbols"] == ["SONY"]
    assert comparison["valid_count"] == 1
    assert comparison["median"] is None
    assert comparison["limitations"]
    assert comparison["subject"]["measure"]["value"] == 10.8037
    assert comparison["peers"][0]["measure"]["value"] == 1.9241
    assert peer["citation"] == f"[[financial:{peer['reference_id']}]]"
    assert coverage.citable_sec_passage_count == 2
    assert len(coverage.relative_valuation) == 1
    (metric,) = coverage.relative_valuation
    assert metric.metric == comparison["metric"]
    assert metric.eligible_peers == ("SONY",)
    assert metric.saved_median is None


def test_shared_return_ratios_and_peer_only_multiples_cannot_support_relative_valuation(
    financial_set, complete_set
):
    snapshot = with_peer_observations(
        financial_set,
        subject_fields={"returnOnEquityTTM": 0.12},
        peer_fields={"returnOnEquityTTM": 0.09, "evToSalesTTM": 1.9},
    )

    coverage = project_memo_evidence_coverage(
        saved_inputs.assemble(complete_set), snapshot
    )

    assert coverage.relative_valuation == ()
    for heading in (
        "Relative Valuation\n------------------",
        "## **Relative**  Valuation",
    ):
        with pytest.raises(ValueError, match="eligible trading multiple"):
            coverage.complete_memo(
                f"# AAPL\n\n{heading}\n\nSony trades at 1.9x sales.", snapshot
            )


@pytest.mark.parametrize("basis", ["quote", "calculation", "chart"])
def test_opening_distinguishes_statement_inputs_from_market_observations(
    complete_set, published, spec, basis
):
    assessments = saved_inputs.assemble(
        complete_set.model_copy(update={"assessments": complete_set.assessments[-1:]})
    )
    coverage = project_memo_evidence_coverage(assessments, published)
    gap = (
        "The selected financial evidence did not supply a comparable trading multiple "
        "for both the company and a named peer."
    )
    text = (
        f"# AAPL\n\nEarly\u2028results.\n\n{gap}\n\n## Supporting notes"
        f"\n\n### Timing\n\n*{gap}*\n\nFiscal dates vary."
        f"\n\n- First item.\n- {gap}\n- Third item."
        f"\n- {gap}\n\n  Keep this paragraph in its item."
        f"\n\n> Start of quote.\n>\n> {gap}\n>\n> End of quote."
    )
    charts = ()
    cited_ids = ()
    if basis == "chart":
        text, charts = resolve_memo_charts(
            f"{text}\n\n{chart_fixtures.MARKER}", (spec,), published
        )
        assert charts
    else:
        citation = next(
            ref.id
            for ref in published.references
            if ref.kind == basis
            and (
                basis == "quote"
                or {
                    item.fiscal_year
                    for item in published.content.calculations[ref.position].inputs
                }
                == {2025, 2026}
            )
        )
        cited_ids = (citation,)

    memo = coverage.complete_memo(text, published, cited_ids=cited_ids, charts=charts)

    opening = memo.split("\n\n")[1]
    assert "FY2025, FY2026" in opening
    if basis == "quote":
        assert "market quote" in opening and "available" in opening
        assert "uses reported financial statements" not in opening
    else:
        assert "uses reported financial statements" in opening
    assert memo.count("## Supporting notes") == 1
    assert "Early\u2028results." in memo and "Fiscal dates vary." in memo
    assert memo.count("comparable trading multiple") == 1
    assert (
        memo.index("## Supporting notes") < memo.index(gap) < memo.index("### Timing")
    )
    rendered = MarkdownIt("commonmark").render(memo)
    items = [fragment.split("</li>", 1)[0] for fragment in rendered.split("<li>")[1:]]
    first, third, continuing = items
    assert "First item." in first and "Third item." in third
    assert "Keep this paragraph in its item." in continuing
    before_quote, quote = rendered.split("<blockquote>", 1)
    assert "Start of quote." not in before_quote
    assert "Start of quote." in quote and "End of quote." in quote


async def test_financial_only_writer_opens_with_saved_statement_coverage_and_keeps_citations(
    complete_set, published
):
    assessments = saved_inputs.assemble(
        complete_set.model_copy(update={"assessments": complete_set.assessments[-1:]})
    )
    (question,) = assessments.assessments
    entry = question.model_dump(mode="json", exclude={"passage_ids"})
    entry.update(
        citation_label_prefix="Q1",
        span_excerpts={},
        passage_uuid_by_span_id={},
        passage_groups={},
    )
    inputs = assemble_financial_memo_input(
        assessments, published, financial_analysis_set_id=published.id
    )
    selected = initial_financial_configuration(
        prompt_version=EVIDENCE_COVERAGE_PROMPT_VERSION
    )
    config = recover_financial_configuration(selected.model_dump_json())
    assert initial_financial_configuration().evidence_coverage_version is None
    statement = next(
        ref
        for ref in published.references
        if ref.kind == "statement"
        and published.content.preparation.inputs.financial_drafts[
            ref.position
        ].fiscal_year
        == 2026
    )
    marker = f"[[financial:{statement.id}]]"

    def respond(messages, info):
        request = messages[0]
        packet = json.loads(request.parts[0].content.split("\n", 1)[1])
        assert packet["evidence_coverage"] == {
            "citable_sec_passage_count": 0,
            "statement_periods": [
                {
                    "fiscal_year": 2025,
                    "period": "FY",
                    "fiscal_period_end": "2025-09-27",
                },
                {
                    "fiscal_year": 2026,
                    "period": "FY",
                    "fiscal_period_end": "2026-09-26",
                },
            ],
            "relative_valuation": [],
        }
        assert "uncited assessments as leads" in request.instructions
        assert "Market quote times and TTM observation dates" in request.instructions
        assert "eligible_peers" in request.instructions
        draft = {
            "research_memo": f"# AAPL\n\nRevenue reached $478.8 billion. {marker}",
            "assumptions": [],
            "ranked_research_backlog": [],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

    result = await run_memo_writer(
        inputs=inputs,
        configuration=config,
        model=FunctionModel(respond),
        load_sec_excerpts=preloaded_sec_excerpts(
            SecProjection([entry], {}, assessments.content_digest)
        ),
    )

    title, opening, analysis, notes, gap = result.output.research_memo.split("\n\n")
    assert title == "# AAPL"
    assert "FY2026" in opening and "no citable evidence" in opening
    assert "FY2025" not in opening
    assert marker in analysis
    assert notes == "## Supporting notes"
    assert "comparable trading multiple" in gap
    assert "Relative Valuation" not in result.output.research_memo
    assert "[[passage:" not in result.output.research_memo
