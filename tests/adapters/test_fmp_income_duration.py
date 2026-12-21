"""Income duration evidence and calculation handoff at the public FMP facade."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from app.domain.financial_analysis.income import analyze_income_history
from app.domain.standardized_facts import (
    FinancialPeriodBasis,
    ProviderPayloadInterpretationError,
)
from app.external_apis.adapters.fmp import FMPDataset, FMPProvider
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)


@pytest.fixture
def documented_income_row() -> dict[str, object]:
    path = Path(__file__).parents[1] / "fixtures" / "fmp_income_duration.json"
    return json.loads(path.read_text())["response"][0]


def income_payload(
    rows: list[dict[str, object]], *, request_period: str = "quarter"
) -> DurableProviderPayload:
    return DurableProviderPayload(
        id=25,
        research_job_id=UUID("11111111-1111-1111-1111-111111111111"),
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.FINANCIAL,
        dataset=FMPDataset.INCOME_STATEMENT,
        request_params={"symbol": "AAPL", "period": request_period, "limit": 24},
        symbol="AAPL",
        raw_data=rows,
        source_provider_payload_id=11,
        observed_at=datetime(2026, 10, 18, tzinfo=UTC),
    )


def test_documented_annual_income_preserves_verified_basis_and_bronze_lineage(
    documented_income_row,
):
    payload = income_payload([documented_income_row], request_period="annual")
    (fact,) = FMPProvider.interpret_memo_statements([payload])

    assert fact.period_basis == FinancialPeriodBasis.ANNUAL
    assert fact.duration_start is None
    assert fact.duration_end is None
    assert fact.key_line_items["revenue"] == 416161000000
    assert fact.source_observed_at == payload.observed_at
    assert fact.mapping_metadata["_source"] == {
        "provider_payload_id": 25,
        "source_provider_payload_id": 11,
        "provider": "FMP",
        "dataset": "income-statement",
        "source_index": 0,
    }


@pytest.mark.parametrize("quarter", ["Q1", "Q2", "Q3", "Q4"])
def test_synthetic_quarter_labels_do_not_turn_annual_evidence_into_duration_policy(
    documented_income_row,
    quarter,
):
    row = {**documented_income_row, "period": quarter, "netIncome": 0}
    (fact,) = FMPProvider.interpret_memo_statements([income_payload([row])])

    assert fact.period == quarter
    assert fact.period_basis is None
    assert fact.duration_start is None
    assert fact.duration_end is None
    assert fact.key_line_items["net_income"] == 0


@pytest.mark.parametrize("supplied_start", [None, "2025-04-01", "2025-01-01"])
def test_synthetic_quarter_intervals_and_unrecognized_basis_remain_unverified(
    documented_income_row,
    supplied_start,
):
    row = {
        **documented_income_row,
        "date": "2025-06-30",
        "period": "Q2",
        "periodBasis": "discrete_quarter",
    }
    if supplied_start is not None:
        row["startDate"] = supplied_start
    (fact,) = FMPProvider.interpret_memo_statements([income_payload([row])])

    assert fact.period_basis is None
    assert fact.ancillary_line_items["periodBasis"] == "discrete_quarter"
    if supplied_start is None:
        assert fact.duration_start is None
        assert fact.duration_end is None
    else:
        assert fact.duration_start.date().isoformat() == supplied_start
        assert fact.duration_end == datetime(2025, 6, 30, tzinfo=UTC)


def test_quarter_request_rejects_the_documented_annual_response(
    documented_income_row,
):
    with pytest.raises(ProviderPayloadInterpretationError, match="request period"):
        FMPProvider.interpret_memo_statements([income_payload([documented_income_row])])


@pytest.mark.parametrize("supply_intervals", [False, True])
def test_facade_income_history_keeps_unknown_quarterly_growth_and_actual_zeroes(
    documented_income_row,
    supply_intervals,
):
    # These quarter rows are synthetic; the public provider example is annual.
    rows = [
        {
            **documented_income_row,
            "fiscalYear": str(year),
            "date": f"{year}-06-30",
            "period": "Q2",
            "revenue": revenue,
            "netIncome": 0,
            **({"startDate": f"{year}-04-01"} if supply_intervals else {}),
        }
        for year, revenue in [(2024, 100), (2025, 150)]
    ]
    facts = FMPProvider.interpret_memo_statements([income_payload(rows)])
    results = analyze_income_history(facts)
    current_growth = next(
        result
        for result in results
        if result.formula_id == "revenue.growth.v1"
        and result.inputs[-1].fiscal_year == 2025
    )
    current_margin = next(
        result
        for result in results
        if result.formula_id == "net_income.margin.v1"
        and result.inputs[-1].fiscal_year == 2025
    )

    assert current_growth.value is None
    assert current_growth.exclusion_reasons == ("unknown_period_basis",)
    assert [item.value for item in current_growth.inputs] == [100, 150]
    assert [item.period for item in current_growth.inputs] == ["Q2", "Q2"]
    assert [
        item.mapping_metadata["_source"]["source_index"]
        for item in current_growth.inputs
    ] == [0, 1]
    assert current_margin.value == 0
    assert current_margin.exclusion_reasons == ()
