"""Observable cash-flow and balance analysis over detached facts."""

from datetime import UTC, datetime
import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.domain.financial_analysis.cash_flow import (
    analyze_cash_flow_history,
    calculate_balance_change,
    calculate_cash_conversion,
    calculate_current_ratio,
    calculate_fcf_per_share,
    calculate_fcf_reconciliation,
    retain_capital_return_context,
)
from app.domain.standardized_facts.drafts import FinancialFactDraft
from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    FinancialPeriodBasis,
    StandardMetric,
)
from app.external_apis.adapters.fmp import FMPProvider
from app.domain.financial_payloads import DurableTtmSnapshot


def statement(kind, values, *, year=2025, period="FY", basis=None, currency="USD"):
    if basis is None:
        basis = (
            FinancialPeriodBasis.POINT_IN_TIME
            if kind == FinancialFactKind.BALANCE_SHEET
            else FinancialPeriodBasis.ANNUAL
        )
    return FinancialFactDraft(
        kind=kind,
        symbol="TEST",
        fiscal_year=year,
        period=period,
        fiscal_period_end=datetime(
            year, 12 if period == "FY" else int(period[1]) * 3, 28, tzinfo=UTC
        ),
        currency=currency,
        period_basis=basis,
        metric_units={
            key: "shares" if key == "diluted_weighted_average_shares" else "currency"
            for key in values
        },
        key_line_items=values,
        ancillary_line_items={},
        mapping_metadata={
            "_source": {"provider_payload_id": year, "dataset": str(kind)}
        },
    )


def test_cash_conversion_preserves_same_duration_earnings_and_cash_flow():
    cash = statement(FinancialFactKind.CASH_FLOW, {"operating_cash_flow": 120.0})
    income = statement(FinancialFactKind.INCOME_STATEMENT, {"net_income": 80.0})
    result = calculate_cash_conversion(cash, income)
    assert result.value == 1.5
    assert result.unit == "fraction"
    assert result.formula_id == "operating_cash_flow.cash_conversion.v1"
    assert [item.value for item in result.inputs] == [120.0, 80.0]
    assert result.inputs[0].mapping_metadata["_source"] == {
        "provider_payload_id": 2025,
        "dataset": "cash_flow",
    }


@pytest.mark.parametrize(
    ("cash_changes", "income_changes", "reason"),
    [
        ({"period_basis": None}, {}, "unknown_period_basis"),
        (
            {"period": "Q2", "period_basis": FinancialPeriodBasis.DISCRETE_QUARTER},
            {},
            "incomparable_fiscal_periods",
        ),
        ({}, {"currency": "EUR"}, "currency_mismatch"),
        ({}, {"currency": None}, "unknown_currency"),
        ({}, {"key_line_items": {}}, "missing_value"),
        ({}, {"key_line_items": {"net_income": 0.0}}, "nonpositive_net_income"),
        ({}, {"key_line_items": {"net_income": -10.0}}, "nonpositive_net_income"),
        (
            {"metric_units": {"operating_cash_flow": "thousands"}},
            {},
            "incompatible_unit",
        ),
        ({}, {"fiscal_year": 2024}, "incomparable_fiscal_periods"),
        ({}, {"symbol": "OTHER"}, "company_mismatch"),
        (
            {"duration_start": datetime(2025, 1, 1, tzinfo=UTC)},
            {},
            "unknown_flow_duration",
        ),
    ],
)
def test_cash_conversion_excludes_unusable_or_incompatible_inputs(
    cash_changes, income_changes, reason
):
    cash = statement(
        FinancialFactKind.CASH_FLOW, {"operating_cash_flow": 120.0}
    ).model_copy(update=cash_changes)
    income = statement(
        FinancialFactKind.INCOME_STATEMENT, {"net_income": 80.0}
    ).model_copy(update=income_changes)
    result = calculate_cash_conversion(cash, income)
    assert result.value is None
    assert reason in result.exclusion_reasons


@pytest.mark.parametrize(
    "basis,start",
    [
        (FinancialPeriodBasis.DISCRETE_QUARTER, datetime(2025, 4, 1, tzinfo=UTC)),
        (FinancialPeriodBasis.YEAR_TO_DATE, datetime(2025, 1, 1, tzinfo=UTC)),
    ],
)
def test_known_quarter_and_ytd_durations_remain_distinct(basis, start):
    cash = statement(
        FinancialFactKind.CASH_FLOW,
        {"operating_cash_flow": 120.0},
        period="Q2",
        basis=basis,
    ).model_copy(
        update={
            "duration_start": start,
            "duration_end": datetime(2025, 6, 28, tzinfo=UTC),
        }
    )
    income = statement(
        FinancialFactKind.INCOME_STATEMENT,
        {"net_income": 80.0},
        period="Q2",
        basis=basis,
    ).model_copy(
        update={
            "duration_start": start,
            "duration_end": datetime(2025, 6, 28, tzinfo=UTC),
        }
    )
    result = calculate_cash_conversion(cash, income)
    assert result.value == 1.5
    assert result.inputs[0].period_basis == basis
    assert result.inputs[0].duration_start == start


def test_cross_statement_quarter_cannot_mix_discrete_and_ytd():
    end = datetime(2025, 6, 28, tzinfo=UTC)
    cash = statement(
        FinancialFactKind.CASH_FLOW,
        {"operating_cash_flow": 120.0},
        period="Q2",
        basis=FinancialPeriodBasis.YEAR_TO_DATE,
    ).model_copy(
        update={"duration_start": datetime(2025, 1, 1, tzinfo=UTC), "duration_end": end}
    )
    income = statement(
        FinancialFactKind.INCOME_STATEMENT,
        {"net_income": 80.0},
        period="Q2",
        basis=FinancialPeriodBasis.DISCRETE_QUARTER,
    ).model_copy(
        update={"duration_start": datetime(2025, 4, 1, tzinfo=UTC), "duration_end": end}
    )
    result = calculate_cash_conversion(cash, income)
    assert result.value is None
    assert "incomparable_flow_duration" in result.exclusion_reasons


def test_signed_capex_reconciles_without_overwriting_reported_fcf():

    cash = statement(
        FinancialFactKind.CASH_FLOW,
        {
            "operating_cash_flow": 120.0,
            "capital_expenditure": -20.0,
            "free_cash_flow": 95.0,
        },
    ).model_copy(
        update={"mapping_metadata": {"capital_expenditure_sign": "outflow_negative"}}
    )
    reconciled, discrepancy, spending = calculate_fcf_reconciliation(cash)
    assert reconciled.value == 100.0
    assert discrepancy.value == -5.0
    assert spending.value == 20.0
    assert spending.inputs[0].value == -20.0
    assert discrepancy.inputs[2].value == 95.0
    assert cash.key_line_items["free_cash_flow"] == 95.0
    assert discrepancy.formula_id == "free_cash_flow.reported_minus_reconciled.v1"


def test_current_ratio_uses_same_instant_balance_values():

    balance = statement(
        FinancialFactKind.BALANCE_SHEET,
        {"total_current_assets": 150.0, "total_current_liabilities": 100.0},
    )
    result = calculate_current_ratio(balance)
    assert result.value == 1.5
    assert result.inputs[0].period_basis == FinancialPeriodBasis.POINT_IN_TIME
    assert result.formula_id == "liquidity.current_ratio.v1"


def test_fcf_per_share_uses_reported_fcf_and_compatible_diluted_average():

    cash = statement(FinancialFactKind.CASH_FLOW, {"free_cash_flow": 95.0})
    income = statement(
        FinancialFactKind.INCOME_STATEMENT,
        {"diluted_weighted_average_shares": 10.0, "shares_outstanding": 100.0},
    )
    result = calculate_fcf_per_share(cash, income)
    assert result.value == 9.5
    assert result.unit == "currency_per_share"
    assert result.currency == "USD"
    assert result.inputs[1].metric == "diluted_weighted_average_shares"


def test_debt_and_cash_changes_use_point_in_time_balances():

    prior = statement(
        FinancialFactKind.BALANCE_SHEET,
        {"total_debt": 80.0, "total_cash": 10.0},
        year=2024,
    )
    current = statement(
        FinancialFactKind.BALANCE_SHEET, {"total_debt": 65.0, "total_cash": 30.0}
    )
    debt = calculate_balance_change(current, prior, metric=StandardMetric.TOTAL_DEBT)
    cash = calculate_balance_change(current, prior, metric=StandardMetric.TOTAL_CASH)
    assert debt.value == -15.0
    assert cash.value == 20.0
    assert debt.unit == "currency"
    assert debt.currency == "USD"
    assert debt.formula_id == "total_debt.absolute_change.v1"


def test_history_analysis_joins_owned_periods_and_retains_missing_income_gap():

    facts = [
        statement(
            FinancialFactKind.CASH_FLOW,
            {
                "free_cash_flow": 95.0,
                "operating_cash_flow": 120.0,
                "capital_expenditure": -20.0,
            },
        ),
        statement(
            FinancialFactKind.BALANCE_SHEET,
            {
                "total_cash": 30.0,
                "total_debt": 65.0,
                "total_current_assets": 150.0,
                "total_current_liabilities": 100.0,
            },
        ),
    ]
    results = {item.formula_id: item for item in analyze_cash_flow_history(facts)}
    assert (
        "missing_income_statement"
        in results["free_cash_flow.per_diluted_share.v1"].exclusion_reasons
    )
    assert (
        "missing_income_statement"
        in results["operating_cash_flow.cash_conversion.v1"].exclusion_reasons
    )
    assert results["liquidity.current_ratio.v1"].value == 1.5
    assert results["total_cash.absolute_change.v1"].inputs[0].value == 30.0


def test_provider_capital_returns_keep_snapshot_provenance_and_definitions():

    source = DurableTtmSnapshot(
        id=17,
        research_job_id=uuid4(),
        provider="FMP",
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=datetime(2026, 10, 17, tzinfo=UTC),
        observed_at=datetime(2026, 10, 17, tzinfo=UTC),
        status="success",
        http_status=200,
        raw_data=json.loads(
            (
                Path(__file__).parents[2] / "fixtures/fmp_key_metrics_ttm.json"
            ).read_text()
        ),
    )
    (original,) = FMPProvider.interpret_ttm(source)
    (context,) = retain_capital_return_context((original,))
    assert context.bronze_snapshot_id == 17
    assert context.source_row_index == 0
    assert context.source_observed_at == original.source_observed_at
    assert context.reporting_period_end is None
    assert {item.metric for item in context.measures} == {
        "return_on_invested_capital",
        "return_on_capital_employed",
    }
    assert all(item in original.measures for item in context.measures)
    assert all(item.definition and item.definition_source for item in context.measures)


@pytest.mark.parametrize(
    "value,expected,reason",
    [
        (0.0, 0.0, None),
        (None, None, "missing_value"),
        (-10.0, None, "nonpositive_current_liabilities"),
    ],
)
def test_current_ratio_preserves_zero_assets_and_excludes_invalid_denominators(
    value, expected, reason
):

    values = {"total_current_assets": 0.0, "total_current_liabilities": 20.0}
    if value is None:
        del values["total_current_liabilities"]
    elif value < 0:
        values["total_current_liabilities"] = value
    result = calculate_current_ratio(statement(FinancialFactKind.BALANCE_SHEET, values))
    assert result.value == expected
    if reason:
        assert reason in result.exclusion_reasons


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"period_basis": None}, "requires_point_in_time_balance"),
        (
            {"duration_start": datetime(2025, 1, 1, tzinfo=UTC)},
            "incompatible_balance_duration",
        ),
        ({"currency": None}, "unknown_currency"),
        (
            {
                "metric_units": {
                    "total_current_assets": "currency",
                    "total_current_liabilities": "shares",
                }
            },
            "incompatible_unit",
        ),
        (
            {
                "key_line_items": {
                    "total_current_assets": 30.0,
                    "total_current_liabilities": 0.0,
                }
            },
            "nonpositive_current_liabilities",
        ),
    ],
)
def test_current_ratio_retains_explicit_balance_gaps(changes, reason):

    balance = statement(
        FinancialFactKind.BALANCE_SHEET,
        {"total_current_assets": 30.0, "total_current_liabilities": 10.0},
    ).model_copy(update=changes)
    result = calculate_current_ratio(balance)
    assert result.value is None
    assert reason in result.exclusion_reasons


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"currency": "EUR"}, "currency_mismatch"),
        ({"period": "Q2"}, "incomparable_fiscal_periods"),
        ({"fiscal_year": 2023}, "nonconsecutive_fiscal_years"),
        (
            {"period_basis": FinancialPeriodBasis.ANNUAL},
            "requires_point_in_time_balance",
        ),
        ({"key_line_items": {}}, "missing_value"),
        (
            {"fiscal_period_end": datetime(2024, 6, 28, tzinfo=UTC)},
            "incomparable_period_ends",
        ),
    ],
)
def test_balance_changes_do_not_treat_missing_or_incompatible_balances_as_zero(
    changes, reason
):

    prior = statement(
        FinancialFactKind.BALANCE_SHEET, {"total_debt": 10.0}, year=2024
    ).model_copy(update=changes)
    current = statement(FinancialFactKind.BALANCE_SHEET, {"total_debt": 0.0})
    result = calculate_balance_change(current, prior, metric=StandardMetric.TOTAL_DEBT)
    assert result.value is None
    assert reason in result.exclusion_reasons


@pytest.mark.parametrize(
    "shares,reason",
    [
        (0.0, "nonpositive_diluted_shares"),
        (-2.0, "nonpositive_diluted_shares"),
        (None, "missing_value"),
    ],
)
def test_fcf_per_share_never_substitutes_point_in_time_shares(shares, reason):

    values = {"shares_outstanding": 100.0}
    if shares is not None:
        values["diluted_weighted_average_shares"] = shares
    income = statement(FinancialFactKind.INCOME_STATEMENT, values)
    result = calculate_fcf_per_share(
        statement(FinancialFactKind.CASH_FLOW, {"free_cash_flow": 10.0}), income
    )
    assert result.value is None
    assert reason in result.exclusion_reasons


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"period_basis": None}, "unknown_period_basis"),
        ({"currency": "EUR"}, "currency_mismatch"),
        ({"period": "Q2"}, "incomparable_fiscal_periods"),
        (
            {"metric_units": {"diluted_weighted_average_shares": "currency"}},
            "incompatible_unit",
        ),
        (
            {
                "duration_start": datetime(2025, 1, 1, tzinfo=UTC),
                "duration_end": datetime(2025, 12, 28, tzinfo=UTC),
            },
            "incomparable_flow_duration",
        ),
    ],
)
def test_fcf_per_share_requires_known_matching_durations_and_units(changes, reason):

    income = statement(
        FinancialFactKind.INCOME_STATEMENT, {"diluted_weighted_average_shares": 10.0}
    ).model_copy(update=changes)
    result = calculate_fcf_per_share(
        statement(FinancialFactKind.CASH_FLOW, {"free_cash_flow": 10.0}), income
    )
    assert result.value is None
    assert reason in result.exclusion_reasons


def test_missing_reported_fcf_does_not_hide_reconciliation_and_missing_capex_is_not_zero():

    cash = statement(
        FinancialFactKind.CASH_FLOW,
        {"operating_cash_flow": 120.0, "capital_expenditure": -20.0},
    ).model_copy(
        update={"mapping_metadata": {"capital_expenditure_sign": "outflow_negative"}}
    )
    reconciled, discrepancy, _ = calculate_fcf_reconciliation(cash)
    assert reconciled.value == 100.0
    assert discrepancy.value is None
    assert "missing_value" in discrepancy.exclusion_reasons
    missing_capex = cash.model_copy(
        update={"key_line_items": {"operating_cash_flow": 120.0}}
    )
    assert all(
        result.value is None for result in calculate_fcf_reconciliation(missing_capex)
    )


def test_unknown_sign_convention_is_a_gap_and_source_positive_capex_remains_signed():

    cash = statement(
        FinancialFactKind.CASH_FLOW,
        {
            "operating_cash_flow": 120.0,
            "capital_expenditure": 20.0,
            "free_cash_flow": 140.0,
        },
    )
    assert all(
        "unknown_capex_sign_convention" in result.exclusion_reasons
        for result in calculate_fcf_reconciliation(cash)
    )
    reconciled, discrepancy, spending = calculate_fcf_reconciliation(
        cash.model_copy(
            update={
                "mapping_metadata": {"capital_expenditure_sign": "outflow_negative"}
            }
        )
    )
    assert reconciled.value == 140.0
    assert discrepancy.value == 0.0
    assert spending.value is None
    assert "capex_is_not_outflow" in spending.exclusion_reasons
    assert reconciled.inputs[1].value == 20.0


@pytest.mark.parametrize("duplicate,other_symbol", [(True, False), (False, True)])
def test_history_rejects_ambiguous_selection(duplicate, other_symbol):

    cash = statement(FinancialFactKind.CASH_FLOW, {"operating_cash_flow": 120.0})
    second = (
        cash
        if duplicate
        else cash.model_copy(update={"symbol": "OTHER" if other_symbol else "TEST"})
    )
    with pytest.raises(ValueError, match="Duplicate|one company"):
        analyze_cash_flow_history([cash, second])


def test_history_analysis_matches_income_by_fiscal_period_instead_of_input_order():
    results = analyze_cash_flow_history(
        [
            statement(
                FinancialFactKind.INCOME_STATEMENT,
                {"net_income": 40.0, "diluted_weighted_average_shares": 5.0},
                year=2024,
            ),
            statement(
                FinancialFactKind.CASH_FLOW,
                {"operating_cash_flow": 120.0, "free_cash_flow": 95.0},
            ),
            statement(
                FinancialFactKind.INCOME_STATEMENT,
                {"net_income": 80.0, "diluted_weighted_average_shares": 10.0},
            ),
        ]
    )
    by_formula = {result.formula_id: result for result in results}
    assert by_formula["operating_cash_flow.cash_conversion.v1"].value == 1.5
    assert by_formula["free_cash_flow.per_diluted_share.v1"].value == 9.5
    assert all(
        item.fiscal_year == 2025
        for item in by_formula["free_cash_flow.per_diluted_share.v1"].inputs
    )


def test_capital_return_context_preserves_unavailable_acquisition_outcomes():
    source = DurableTtmSnapshot(
        id=17,
        research_job_id=uuid4(),
        provider="FMP",
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=datetime(2026, 10, 17, tzinfo=UTC),
        observed_at=datetime(2026, 10, 17, tzinfo=UTC),
        status="unavailable",
        http_status=200,
        raw_data=[],
    )
    original = FMPProvider.interpret_ttm(source)
    context = retain_capital_return_context(original)
    assert context == tuple(original)
    assert context[0].unavailable_reason is not None
    assert context[0].measures == ()
