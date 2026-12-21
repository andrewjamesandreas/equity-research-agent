"""Shared eligibility and result construction for pure historical calculations."""

from math import isfinite

from app.domain.financial_analysis.results import CalculationInput, CalculationResult
from app.domain.standardized_facts.drafts import FinancialFactDraft
from app.domain.standardized_facts.metrics import FinancialPeriodBasis, StandardMetric

_SHARES = StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES


def _input_reasons(inputs: tuple[CalculationInput, ...]) -> list[str]:
    reasons = [reason for item in inputs for reason in item.exclusion_reasons]
    for item in inputs:
        expected_unit = "shares" if item.metric == _SHARES else "currency"
        if item.unit is None:
            reasons.append("unknown_unit")
        elif item.unit != expected_unit:
            reasons.append("incompatible_unit")
        if expected_unit == "currency" and item.currency is None:
            reasons.append("unknown_currency")
        if item.metric == _SHARES and item.value is not None and item.value <= 0:
            reasons.append("nonpositive_diluted_shares")
    currencies = {item.currency for item in inputs if item.unit == "currency"}
    if len(currencies - {None}) > 1:
        reasons.append("currency_mismatch")
    if len({item.symbol for item in inputs}) > 1:
        reasons.append("company_mismatch")
    return reasons


def _period_reasons(current: FinancialFactDraft) -> list[str]:
    if current.period_basis is None:
        return ["unknown_period_basis"]
    if current.period == "FY":
        if current.period_basis != FinancialPeriodBasis.ANNUAL:
            return ["incomparable_period_basis"]
    elif current.period in {"Q1", "Q2", "Q3", "Q4"}:
        if current.period_basis not in {
            FinancialPeriodBasis.DISCRETE_QUARTER,
            FinancialPeriodBasis.YEAR_TO_DATE,
        }:
            return ["incomparable_period_basis"]
    else:
        return ["incomparable_fiscal_periods"]
    if (current.duration_start is None) != (current.duration_end is None):
        return ["unknown_flow_duration"]
    if current.duration_start is not None and current.duration_end is not None:
        days = (current.duration_end.date() - current.duration_start.date()).days + 1
        if current.duration_end.date() != current.fiscal_period_end.date() or days <= 0:
            return ["incomparable_flow_duration"]
        if (
            current.period_basis == FinancialPeriodBasis.ANNUAL
            and not 350 <= days <= 380
        ):
            return ["incomparable_flow_duration"]
        if (
            current.period_basis == FinancialPeriodBasis.DISCRETE_QUARTER
            and not 75 <= days <= 105
        ):
            return ["incomparable_flow_duration"]
    elif current.period_basis == FinancialPeriodBasis.YEAR_TO_DATE:
        return ["unknown_flow_duration"]
    return []


def _result(
    formula_id: str,
    inputs: tuple[CalculationInput, ...],
    unit: str,
    value: float | None,
    reasons: list[str],
    *,
    currency: str | None = None,
    annual_intervals: int | None = None,
) -> CalculationResult:
    if value is not None and not isfinite(value):
        reasons = [*reasons, "nonfinite_result"]
    return CalculationResult(
        formula_id=formula_id,
        value=None if reasons else value,
        unit=unit,
        currency=currency,
        inputs=inputs,
        exclusion_reasons=tuple(dict.fromkeys(reasons)),
        annual_intervals=annual_intervals,
    )
