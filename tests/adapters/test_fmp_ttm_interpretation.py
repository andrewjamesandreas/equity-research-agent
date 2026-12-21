"""TTM interpretation through the provider facade, independent of acquisition."""

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.external_apis.adapters.fmp import FMPProvider
from app.domain.financial_payloads import DurableTtmSnapshot


# Independent expectations for the approved FMP sample, retrieved 2026-10-17:
# https://site.financialmodelingprep.com/developer/docs/stable/key-metrics-ttm
EXPECTED = [
    ("marketCap", "market_cap", "currency"),
    ("enterpriseValueTTM", "enterprise_value", "currency"),
    ("evToSalesTTM", "enterprise_value_to_revenue", "multiple"),
    ("evToOperatingCashFlowTTM", "enterprise_value_to_operating_cash_flow", "multiple"),
    ("evToFreeCashFlowTTM", "enterprise_value_to_free_cash_flow", "multiple"),
    ("evToEBITDATTM", "enterprise_value_to_ebitda", "multiple"),
    ("netDebtToEBITDATTM", "net_debt_to_ebitda", "ratio"),
    ("currentRatioTTM", "current_ratio", "ratio"),
    ("incomeQualityTTM", "income_quality", "ratio"),
    ("grahamNumberTTM", "graham_number", "currency_per_share"),
    ("grahamNetNetTTM", "graham_net_net", "currency_per_share"),
    ("taxBurdenTTM", "tax_burden", "ratio"),
    ("interestBurdenTTM", "interest_burden", "ratio"),
    ("workingCapitalTTM", "working_capital", "currency"),
    ("investedCapitalTTM", "invested_capital", "currency"),
    ("returnOnAssetsTTM", "return_on_assets", "ratio"),
    ("operatingReturnOnAssetsTTM", "operating_return_on_assets", "ratio"),
    ("returnOnTangibleAssetsTTM", "return_on_tangible_assets", "ratio"),
    ("returnOnEquityTTM", "return_on_equity", "ratio"),
    ("returnOnInvestedCapitalTTM", "return_on_invested_capital", "ratio"),
    ("returnOnCapitalEmployedTTM", "return_on_capital_employed", "ratio"),
    ("earningsYieldTTM", "earnings_yield", "yield"),
    ("freeCashFlowYieldTTM", "equity_free_cash_flow_yield", "yield"),
    ("capexToOperatingCashFlowTTM", "capex_to_operating_cash_flow", "ratio"),
    ("capexToDepreciationTTM", "capex_to_depreciation", "ratio"),
    ("capexToRevenueTTM", "capex_to_revenue", "ratio"),
    (
        "salesGeneralAndAdministrativeToRevenueTTM",
        "sales_general_administrative_to_revenue",
        "ratio",
    ),
    ("researchAndDevelopementToRevenueTTM", "research_development_to_revenue", "ratio"),
    ("stockBasedCompensationToRevenueTTM", "stock_compensation_to_revenue", "ratio"),
    ("intangiblesToTotalAssetsTTM", "intangibles_to_total_assets", "ratio"),
    ("averageReceivablesTTM", "average_receivables", "currency"),
    ("averagePayablesTTM", "average_payables", "currency"),
    ("averageInventoryTTM", "average_inventory", "currency"),
    ("daysOfSalesOutstandingTTM", "days_sales_outstanding", "days"),
    ("daysOfPayablesOutstandingTTM", "days_payables_outstanding", "days"),
    ("daysOfInventoryOutstandingTTM", "days_inventory_outstanding", "days"),
    ("operatingCycleTTM", "operating_cycle", "days"),
    ("cashConversionCycleTTM", "cash_conversion_cycle", "days"),
    ("freeCashFlowToEquityTTM", "free_cash_flow_to_equity", "currency"),
    ("freeCashFlowToFirmTTM", "free_cash_flow_to_firm", "currency"),
    ("tangibleAssetValueTTM", "tangible_asset_value", "currency"),
    ("netCurrentAssetValueTTM", "net_current_asset_value", "currency"),
]


def approved_sample():
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/fmp_key_metrics_ttm.json").read_text()
    )


@pytest.mark.parametrize("field,metric,unit", EXPECTED)
def test_every_approved_sample_numeric_field_has_explicit_semantics(
    field, metric, unit
):
    source = payload(approved_sample())
    (snapshot,) = FMPProvider.interpret_ttm(source)
    measures = {m.source_field: m for m in snapshot.measures}
    assert (
        set(measures)
        == {key for key, _, _ in EXPECTED}
        == set(source.raw_data[0]) - {"symbol"}
    )
    result = measures[field]
    assert result.metric == metric
    assert result.unit == unit
    assert result.value == source.raw_data[0][field]
    assert result.status == "available"
    assert result.definition and result.definition_source
    assert result.eligibility_rule and result.comparison_direction
    assert result.comparison_eligible == (
        unit not in {"currency", "currency_per_share"}
    )
    assert snapshot.catalog_version == "fmp-key-metrics-ttm/v1"


def payload(rows=None, **changes):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    values = dict(
        id=17,
        research_job_id=uuid4(),
        provider="FMP",
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=now,
        observed_at=now,
        status="success",
        raw_data=rows if rows is not None else [{"symbol": "AAPL"}],
        http_status=200,
    )
    values.update(changes)
    return DurableTtmSnapshot(**values)


def test_ev_fcf_keeps_provider_definition_unknown_currency_and_field_lineage():
    source = payload([{"symbol": "AAPL", "evToFreeCashFlowTTM": 38.5}])
    (snapshot,) = FMPProvider.interpret_ttm(source)
    measure = next(
        m for m in snapshot.measures if m.metric == "enterprise_value_to_free_cash_flow"
    )
    assert measure.value == 38.5
    assert measure.unit == "multiple"
    assert measure.status == "available"
    assert measure.comparison_eligible
    assert measure.source_field == "evToFreeCashFlowTTM"
    assert "FCFF" in measure.definition
    assert measure.definition_source.startswith(
        "https://site.financialmodelingprep.com/"
    )
    assert snapshot.bronze_snapshot_id == 17
    assert snapshot.source_row_index == 0
    assert snapshot.currency is None
    assert snapshot.reporting_period_end is None
    assert snapshot.source_observed_at == source.observed_at


@pytest.mark.parametrize(
    "value,status,reason",
    [
        (None, "missing", "missing_value"),
        (True, "invalid", "not_numeric"),
        (False, "invalid", "not_numeric"),
        ("1.2", "invalid", "not_numeric"),
        (float("nan"), "invalid", "nonfinite_value"),
        (float("inf"), "invalid", "nonfinite_value"),
        (-float("inf"), "invalid", "nonfinite_value"),
    ],
)
def test_unusable_values_have_explicit_reasons(value, status, reason):
    (snapshot,) = FMPProvider.interpret_ttm(
        payload([{"symbol": "AAPL", "earningsYieldTTM": value}])
    )
    measure = next(m for m in snapshot.measures if m.metric == "earnings_yield")
    assert (measure.value, measure.status, measure.reason) == (None, status, reason)
    assert not measure.comparison_eligible
    assert measure.comparison_reason == reason


@pytest.mark.parametrize(
    "field",
    [
        "workingCapitalTTM",
        "cashConversionCycleTTM",
        "freeCashFlowYieldTTM",
        "returnOnEquityTTM",
        "netDebtToEBITDATTM",
        "freeCashFlowToEquityTTM",
    ],
)
@pytest.mark.parametrize("value", [0, -2.5])
def test_real_zeroes_and_meaningful_negatives_are_retained(field, value):
    (snapshot,) = FMPProvider.interpret_ttm(
        payload([{"symbol": "AAPL", "reportedCurrency": "eur", field: value}])
    )
    measure = next(m for m in snapshot.measures if m.source_field == field)
    assert measure.value == value
    assert measure.status == "available"
    assert measure.comparison_eligible
    assert snapshot.currency == "EUR"


@pytest.mark.parametrize("value", [0, -5])
def test_nonpositive_valuation_multiple_is_retained_but_excluded(value):
    (snapshot,) = FMPProvider.interpret_ttm(
        payload([{"symbol": "AAPL", "evToEBITDATTM": value}])
    )
    measure = next(m for m in snapshot.measures if m.source_field == "evToEBITDATTM")
    assert measure.value == value
    assert measure.status == "available"
    assert measure.comparison_reason == "nonpositive_valuation_multiple"


def test_unknown_fields_are_unsupported_and_rows_keep_distinct_source_positions():
    rows = [
        {"symbol": "AAPL", "futureMetric": 5, "extra": {"x": 1}},
        {"symbol": "AAPL", "futureMetric": -2},
    ]
    snapshots = FMPProvider.interpret_ttm(payload(rows))
    assert [s.source_row_index for s in snapshots] == [0, 1]
    assert [
        m.source_field for m in snapshots[0].measures if m.status == "unsupported"
    ] == ["futureMetric", "extra"]
    assert all(
        m.reason == "unsupported_field"
        for s in snapshots
        for m in s.measures
        if m.status == "unsupported"
    )
    assert rows[0]["futureMetric"] == 5


@pytest.mark.parametrize(
    "status,reason",
    [("unavailable", "coverage_unavailable"), ("request_failed", "request_failed")],
)
def test_acquisition_gaps_do_not_become_usable_ttm_facts(status, reason):
    changes = dict(status=status, raw_data=[])
    if status == "request_failed":
        changes.update(
            raw_data=None,
            failure_kind="transport",
            observed_at=None,
            http_status=None,
            retryable=True,
        )
    (snapshot,) = FMPProvider.interpret_ttm(payload(**changes))
    assert snapshot.acquisition_status == status
    assert snapshot.unavailable_reason == reason
    assert snapshot.measures == ()
    assert snapshot.source_row_index == -1
    assert snapshot.currency is None
    assert snapshot.reporting_period_end is None


def test_four_cash_flow_measures_keep_distinct_meanings_and_values():
    source = payload(
        [
            {
                "symbol": "AAPL",
                "evToFreeCashFlowTTM": 20,
                "freeCashFlowYieldTTM": 0.03,
                "freeCashFlowToEquityTTM": 70,
                "freeCashFlowToFirmTTM": 90,
            }
        ]
    )
    (snapshot,) = FMPProvider.interpret_ttm(source)
    values = {m.metric: m.value for m in snapshot.measures if m.value is not None}
    assert values == {
        "enterprise_value_to_free_cash_flow": 20,
        "equity_free_cash_flow_yield": 0.03,
        "free_cash_flow_to_equity": 70,
        "free_cash_flow_to_firm": 90,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "SEC_EDGAR"},
        {"dataset": "other"},
        {"raw_data": [{"symbol": "MSFT"}]},
    ],
)
def test_interpretation_rejects_mismatched_source_identity(changes):
    with pytest.raises(ValueError):
        FMPProvider.interpret_ttm(payload(**changes))
