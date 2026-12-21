"""Pure historical analysis from detached Standardized Facts."""

from datetime import UTC, datetime

import pytest

from app.domain.financial_analysis.income import (
    analyze_income_history,
    calculate_growth,
    calculate_revenue_cagr,
    calculate_margin,
    calculate_margin_change,
    calculate_income_per_share,
    calculate_income_per_share_growth,
)
from app.domain.standardized_facts.drafts import FinancialFactDraft
from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    FinancialPeriodBasis,
    StandardMetric,
)


def income(
    year: int,
    *,
    period: str = "FY",
    currency: str | None = "USD",
    values: dict[str, int | float] | None = None,
    basis: FinancialPeriodBasis | None = FinancialPeriodBasis.ANNUAL,
) -> FinancialFactDraft:
    month = 12 if period == "FY" else int(period[1]) * 3
    return FinancialFactDraft(
        kind=FinancialFactKind.INCOME_STATEMENT,
        symbol="TEST",
        fiscal_year=year,
        period=period,
        fiscal_period_end=datetime(year, month, 28, tzinfo=UTC),
        currency=currency,
        period_basis=basis,
        metric_units={
            "revenue": "currency",
            "net_income": "currency",
            "operating_income": "currency",
            "diluted_weighted_average_shares": "shares",
        },
        key_line_items=values if values is not None else {"revenue": 100.0},
        ancillary_line_items={},
        mapping_metadata={
            "_source": {
                "source_provider_payload_id": f"bronze-{year}-{period}",
                "row": 0,
            },
            "revenue": "revenue",
        },
    )


def test_revenue_growth_retains_absolute_change_and_source_references():
    results = calculate_growth(
        income(2025, values={"revenue": 125.0}),
        income(2024),
        metric=StandardMetric.REVENUE,
    )
    absolute, growth = results
    assert absolute.value == 25.0
    assert absolute.unit == "currency"
    assert absolute.currency == "USD"
    assert growth.value == pytest.approx(0.25)
    assert growth.unit == "fraction"
    assert growth.formula_id == "revenue.growth.v1"
    assert growth.exclusion_reasons == ()
    assert [item.fiscal_year for item in growth.inputs] == [2024, 2025]
    assert growth.inputs[0].mapping_metadata["_source"] == {
        "source_provider_payload_id": "bronze-2024-FY",
        "row": 0,
    }


@pytest.mark.parametrize(
    ("prior_value", "current_value", "absolute", "growth", "reason"),
    [
        (100.0, 0.0, -100.0, -1.0, None),
        (0.0, 10.0, 10.0, None, "nonpositive_prior_value"),
        (-20.0, -10.0, 10.0, None, "nonpositive_prior_value"),
        (100.0, None, None, None, "missing_value"),
    ],
)
def test_growth_preserves_zeroes_and_explains_unusable_bases(
    prior_value, current_value, absolute, growth, reason
):
    values = {} if current_value is None else {"revenue": current_value}
    change, percentage = calculate_growth(
        income(2025, values=values),
        income(2024, values={"revenue": prior_value}),
        metric=StandardMetric.REVENUE,
    )
    assert change.value == absolute
    assert percentage.value == growth
    if reason:
        assert reason in percentage.exclusion_reasons


@pytest.mark.parametrize(
    ("current", "prior", "reason"),
    [
        (income(2025), None, "missing_prior_period"),
        (income(2025), income(2023), "nonconsecutive_fiscal_years"),
        (income(2025, currency="EUR"), income(2024), "currency_mismatch"),
        (income(2025, currency=None), income(2024), "unknown_currency"),
        (
            income(2025, period="Q2", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
            income(2024, period="Q1", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
            "incomparable_fiscal_periods",
        ),
        (income(2025, basis=None), income(2024), "unknown_period_basis"),
    ],
)
def test_growth_excludes_incomparable_or_missing_periods(current, prior, reason):
    absolute, growth = calculate_growth(current, prior, metric=StandardMetric.REVENUE)
    assert absolute.value is None
    assert growth.value is None
    assert reason in growth.exclusion_reasons


def test_quarterly_growth_uses_same_quarter_in_consecutive_years():
    _, growth = calculate_growth(
        income(
            2025,
            period="Q2",
            basis=FinancialPeriodBasis.DISCRETE_QUARTER,
            values={"revenue": 150.0},
        ),
        income(2024, period="Q2", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
        metric=StandardMetric.REVENUE,
    )
    assert growth.value == 0.5


@pytest.mark.parametrize(
    ("prior_basis", "current_basis", "current_start_month", "reason"),
    [
        (
            FinancialPeriodBasis.DISCRETE_QUARTER,
            FinancialPeriodBasis.DISCRETE_QUARTER,
            4,
            None,
        ),
        (None, None, 4, "unknown_period_basis"),
        (
            FinancialPeriodBasis.DISCRETE_QUARTER,
            FinancialPeriodBasis.YEAR_TO_DATE,
            1,
            "incomparable_period_basis",
        ),
        (
            FinancialPeriodBasis.DISCRETE_QUARTER,
            FinancialPeriodBasis.DISCRETE_QUARTER,
            1,
            "incomparable_flow_duration",
        ),
    ],
)
def test_income_history_requires_verified_compatible_quarter_durations(
    prior_basis,
    current_basis,
    current_start_month,
    reason,
):
    # Neutral contract fixtures describe known intervals independently of FMP.
    prior = income(2024, period="Q2", basis=prior_basis).model_copy(
        update={
            "duration_start": datetime(2024, 4, 1, tzinfo=UTC),
            "duration_end": datetime(2024, 6, 28, tzinfo=UTC),
        }
    )
    current = income(
        2025,
        period="Q2",
        basis=current_basis,
        values={"revenue": 150.0},
    ).model_copy(
        update={
            "duration_start": datetime(2025, current_start_month, 1, tzinfo=UTC),
            "duration_end": datetime(2025, 6, 28, tzinfo=UTC),
        }
    )
    results = analyze_income_history([current, prior])
    growth = next(
        result
        for result in results
        if result.formula_id == "revenue.growth.v1"
        and result.inputs[-1].fiscal_year == 2025
    )
    assert [item.fiscal_year for item in growth.inputs] == [2024, 2025]
    assert [item.period for item in growth.inputs] == ["Q2", "Q2"]
    if reason is None:
        assert growth.value == 0.5
        assert growth.exclusion_reasons == ()
    else:
        assert growth.value is None
        assert reason in growth.exclusion_reasons


def test_five_annual_observations_label_four_cagr_intervals():
    result = calculate_revenue_cagr(
        [
            income(year, values={"revenue": revenue})
            for year, revenue in [
                (2021, 100.0),
                (2022, 120.0),
                (2023, 144.0),
                (2024, 172.8),
                (2025, 207.36),
            ]
        ]
    )
    assert result.value == pytest.approx(0.2)
    assert result.annual_intervals == 4
    assert result.formula_id == "revenue.cagr.v1"
    assert len(result.inputs) == 5


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ([income(2021), income(2023), income(2025)], "nonconsecutive_fiscal_years"),
        (
            [income(2024, values={"revenue": 0.0}), income(2025)],
            "nonpositive_cagr_endpoint",
        ),
        (
            [income(2024), income(2025, values={"revenue": -10.0})],
            "nonpositive_cagr_endpoint",
        ),
        ([income(2023), income(2024, values={}), income(2025)], "missing_value"),
        ([income(2024), income(2025, currency="EUR")], "currency_mismatch"),
        ([income(2025)], "insufficient_annual_observations"),
        ([], "insufficient_annual_observations"),
    ],
)
def test_cagr_explains_ineligible_series(facts, reason):
    result = calculate_revenue_cagr(facts)
    assert result.value is None
    assert reason in result.exclusion_reasons


def test_operating_margin_change_is_in_percentage_points():
    prior = income(2024, values={"revenue": 100.0, "operating_income": 20.0})
    current = income(2025, values={"revenue": 200.0, "operating_income": 50.0})
    margin = calculate_margin(current, metric=StandardMetric.OPERATING_INCOME)
    change = calculate_margin_change(
        current, prior, metric=StandardMetric.OPERATING_INCOME
    )
    assert margin.value == 0.25
    assert margin.unit == "fraction"
    assert change.value == pytest.approx(5.0)
    assert change.unit == "percentage_points"
    assert len(change.inputs) == 4


@pytest.mark.parametrize(
    ("values", "expected", "reason"),
    [
        ({"revenue": 100.0, "net_income": 0.0}, 0.0, None),
        ({"revenue": 100.0, "net_income": -20.0}, -0.2, None),
        ({"revenue": 0.0, "net_income": 20.0}, None, "nonpositive_revenue"),
        ({"revenue": -100.0, "net_income": 20.0}, None, "nonpositive_revenue"),
        ({"revenue": 100.0}, None, "missing_value"),
    ],
)
def test_net_margin_requires_positive_revenue(values, expected, reason):
    result = calculate_margin(
        income(2025, values=values), metric=StandardMetric.NET_INCOME
    )
    assert result.value == expected
    if reason:
        assert reason in result.exclusion_reasons


def test_income_per_share_uses_diluted_average_instead_of_outstanding_shares():
    current = income(
        2025,
        values={
            "net_income": 120.0,
            "diluted_weighted_average_shares": 12.0,
            "shares_outstanding": 1000.0,
        },
    )
    prior = income(
        2024, values={"net_income": 100.0, "diluted_weighted_average_shares": 10.0}
    )
    per_share = calculate_income_per_share(current)
    assert per_share.value == 10.0
    assert per_share.unit == "currency_per_share"
    assert per_share.currency == "USD"
    change, growth = calculate_income_per_share_growth(current, prior)
    assert change.value == 0.0
    assert growth.value == 0.0
    shares_change, dilution = calculate_growth(
        current, prior, metric=StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES
    )
    assert shares_change.value == 2.0
    assert shares_change.unit == "shares"
    assert dilution.value == pytest.approx(0.2)


@pytest.mark.parametrize("shares", [None, 0.0, -1.0])
def test_per_share_income_and_dilution_require_positive_diluted_shares(shares):
    values = {"net_income": 100.0, "shares_outstanding": 50.0}
    if shares is not None:
        values["diluted_weighted_average_shares"] = shares
    current = income(2025, values=values)
    prior = income(
        2024, values={"net_income": 100.0, "diluted_weighted_average_shares": 10.0}
    )
    per_share = calculate_income_per_share(current)
    _, dilution = calculate_growth(
        current, prior, metric=StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES
    )
    reason = "missing_value" if shares is None else "nonpositive_diluted_shares"
    assert per_share.value is None
    assert dilution.value is None
    assert reason in per_share.exclusion_reasons
    assert reason in dilution.exclusion_reasons


def test_history_routes_year_over_year_comparisons_and_retains_missing_history():
    facts = [
        income(
            2025,
            period="Q1",
            basis=FinancialPeriodBasis.DISCRETE_QUARTER,
            values={"revenue": 999.0},
        ),
        income(
            2025,
            period="Q2",
            basis=FinancialPeriodBasis.DISCRETE_QUARTER,
            values={"revenue": 150.0},
        ),
        income(2024, period="Q2", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
        income(2024),
    ]
    results = analyze_income_history(facts)
    growths = {
        (result.inputs[-1].fiscal_year, result.inputs[-1].period): result
        for result in results
        if result.formula_id == "revenue.growth.v1"
    }
    assert growths[2025, "Q2"].value == 0.5
    assert [item.period for item in growths[2025, "Q2"].inputs] == ["Q2", "Q2"]
    assert "missing_prior_period" in growths[2025, "Q1"].exclusion_reasons
    assert "missing_prior_period" in growths[2024, "FY"].exclusion_reasons
    assert results[-1].formula_id == "revenue.cagr.v1"
    assert results[-1].annual_intervals == 0


def test_history_rejects_ambiguous_selected_periods():
    with pytest.raises(ValueError, match="Duplicate"):
        analyze_income_history([income(2025), income(2025)])


def test_calculation_references_do_not_alias_mutable_source_metadata():
    prior = income(2024)
    current = income(2025)
    _, growth = calculate_growth(current, prior, metric=StandardMetric.REVENUE)
    prior.mapping_metadata.clear()
    prior.key_line_items["revenue"] = 999.0
    assert growth.inputs[0].value == 100.0
    assert growth.inputs[0].mapping_metadata["_source"] == {
        "source_provider_payload_id": "bronze-2024-FY",
        "row": 0,
    }


@pytest.mark.parametrize(
    ("current", "prior", "reason"),
    [
        (
            income(2025).model_copy(update={"metric_units": {}}),
            income(2024),
            "unknown_unit",
        ),
        (
            income(2025).model_copy(
                update={"metric_units": {"revenue": "USD_millions"}}
            ),
            income(2024),
            "incompatible_unit",
        ),
        (
            income(2025).model_copy(update={"symbol": "OTHER"}),
            income(2024),
            "company_mismatch",
        ),
        (
            income(2025).model_copy(
                update={
                    "duration_start": datetime(2025, 7, 1, tzinfo=UTC),
                    "duration_end": datetime(2025, 12, 28, tzinfo=UTC),
                }
            ),
            income(2024),
            "incomparable_flow_duration",
        ),
        (
            income(2025).model_copy(
                update={"duration_start": datetime(2025, 1, 1, tzinfo=UTC)}
            ),
            income(2024),
            "unknown_flow_duration",
        ),
        (
            income(2025, period="Q2", basis=FinancialPeriodBasis.YEAR_TO_DATE),
            income(2024, period="Q2", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
            "incomparable_period_basis",
        ),
    ],
)
def test_growth_retains_unit_company_and_duration_limitations(current, prior, reason):
    _, growth = calculate_growth(current, prior, metric=StandardMetric.REVENUE)
    assert growth.value is None
    assert reason in growth.exclusion_reasons


def test_earnings_turnaround_keeps_absolute_change_without_percentage_growth():
    current = income(
        2025, values={"net_income": 10.0, "diluted_weighted_average_shares": 10.0}
    )
    prior = income(
        2024, values={"net_income": -20.0, "diluted_weighted_average_shares": 10.0}
    )
    absolute, growth = calculate_growth(
        current, prior, metric=StandardMetric.NET_INCOME
    )
    assert absolute.value == 30.0
    assert growth.value is None
    assert growth.exclusion_reasons == ("nonpositive_prior_value",)
    per_share, per_share_growth = calculate_income_per_share_growth(current, prior)
    assert per_share.value == 3.0
    assert per_share_growth.value is None
    assert per_share_growth.exclusion_reasons == ("nonpositive_prior_value",)


def test_margin_change_rejects_currency_mismatch_and_missing_history():
    current = income(
        2025, currency="EUR", values={"revenue": 100.0, "net_income": 10.0}
    )
    prior = income(2024, values={"revenue": 100.0, "net_income": 20.0})
    result = calculate_margin_change(current, prior, metric=StandardMetric.NET_INCOME)
    assert result.value is None
    assert "currency_mismatch" in result.exclusion_reasons
    missing = calculate_margin_change(current, None, metric=StandardMetric.NET_INCOME)
    assert missing.value is None
    assert "missing_prior_period" in missing.exclusion_reasons


def test_dilution_is_currency_independent_but_per_share_comparison_is_not():
    current = income(
        2025,
        currency="EUR",
        values={"net_income": 100.0, "diluted_weighted_average_shares": 20.0},
    )
    prior = income(
        2024, values={"net_income": 100.0, "diluted_weighted_average_shares": 10.0}
    )
    _, dilution = calculate_growth(
        current, prior, metric=StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES
    )
    assert dilution.value == 1.0
    _, per_share_growth = calculate_income_per_share_growth(current, prior)
    assert per_share_growth.value is None
    assert "currency_mismatch" in per_share_growth.exclusion_reasons


def test_nonfinite_growth_result_is_an_explicit_gap():
    absolute, growth = calculate_growth(
        income(2025, values={"revenue": 1e308}),
        income(2024, values={"revenue": 1e-308}),
        metric=StandardMetric.REVENUE,
    )
    assert absolute.value == 1e308
    assert growth.value is None
    assert growth.exclusion_reasons == ("nonfinite_result",)


def test_cagr_rejects_quarterly_observations_and_keeps_actual_elapsed_years_for_gaps():
    quarterly = calculate_revenue_cagr(
        [
            income(2024, period="Q1", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
            income(2025, period="Q1", basis=FinancialPeriodBasis.DISCRETE_QUARTER),
        ]
    )
    assert quarterly.value is None
    assert "nonannual_series" in quarterly.exclusion_reasons
    gapped = calculate_revenue_cagr([income(2021), income(2023), income(2025)])
    assert gapped.annual_intervals == 4
    assert gapped.value is None


def test_history_ignores_other_statement_kinds_and_rejects_multiple_companies():
    cash_flow = income(2025).model_copy(update={"kind": FinancialFactKind.CASH_FLOW})
    assert analyze_income_history([income(2025), cash_flow]) == analyze_income_history(
        [income(2025)]
    )
    with pytest.raises(ValueError, match="one company"):
        analyze_income_history(
            [income(2024), income(2025).model_copy(update={"symbol": "OTHER"})]
        )


def test_absolute_change_preserves_integer_precision_in_fact_inputs():
    absolute, _ = calculate_growth(
        income(2025, values={"revenue": 9007199254740994}),
        income(2024, values={"revenue": 9007199254740993}),
        metric=StandardMetric.REVENUE,
    )
    assert absolute.value == 1.0
    assert absolute.inputs[0].value == 9007199254740993
