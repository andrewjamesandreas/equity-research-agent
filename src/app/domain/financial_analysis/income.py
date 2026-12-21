"""Pure historical growth calculations over detached Standardized Facts."""

from collections.abc import Sequence

from app.domain.financial_analysis._calculation import (
    _input_reasons,
    _period_reasons,
    _result,
)
from app.domain.financial_analysis.results import CalculationInput, CalculationResult
from app.domain.standardized_facts.drafts import FinancialFactDraft
from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    StandardMetric,
)

_SHARES = StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES


def _comparison_reasons(
    current: FinancialFactDraft, prior: FinancialFactDraft | None
) -> list[str]:
    reasons = _period_reasons(current)
    if prior is None:
        return [*reasons, "missing_prior_period"]
    reasons.extend(_period_reasons(prior))
    if current.fiscal_year != prior.fiscal_year + 1:
        reasons.append("nonconsecutive_fiscal_years")
    if current.period != prior.period:
        reasons.append("incomparable_fiscal_periods")
    if current.period_basis != prior.period_basis:
        reasons.append("incomparable_period_basis")
    if current.kind != prior.kind:
        reasons.append("statement_kind_mismatch")
    distance = (current.fiscal_period_end.date() - prior.fiscal_period_end.date()).days
    if not 350 <= distance <= 380:
        reasons.append("incomparable_period_ends")
    durations = []
    for fact in (prior, current):
        if fact.duration_start is not None and fact.duration_end is not None:
            durations.append(
                (fact.duration_end.date() - fact.duration_start.date()).days
            )
    if len(durations) == 1:
        reasons.append("unknown_flow_duration")
    elif len(durations) == 2 and abs(durations[1] - durations[0]) > 7:
        reasons.append("incomparable_flow_duration")
    return reasons


def calculate_growth(
    current: FinancialFactDraft,
    prior: FinancialFactDraft | None,
    *,
    metric: StandardMetric,
) -> tuple[CalculationResult, CalculationResult]:
    """Return absolute and fractional year-over-year changes with exclusions.

    Annual comparisons require consecutive comparable years. Quarterly comparisons
    require the same fiscal quarter and compatible known duration semantics.
    Only a positive prior value supports percentage growth.
    """
    inputs = tuple(
        CalculationInput.from_fact(fact, metric)
        for fact in (prior, current)
        if fact is not None
    )
    reasons = [*_input_reasons(inputs), *_comparison_reasons(current, prior)]
    absolute = None
    growth = None
    growth_reasons = reasons.copy()
    if not reasons:
        prior_value, current_value = inputs[0].value, inputs[1].value
        if prior_value is not None and current_value is not None:
            absolute = current_value - prior_value
            if prior_value > 0:
                growth = current_value / prior_value - 1
            else:
                growth_reasons.append("nonpositive_prior_value")
    unit = "shares" if metric == _SHARES else "currency"
    return (
        _result(
            f"{metric}.absolute_change.v1",
            inputs,
            unit,
            absolute,
            reasons,
            currency=current.currency if unit == "currency" else None,
        ),
        _result(f"{metric}.growth.v1", inputs, "fraction", growth, growth_reasons),
    )


def calculate_revenue_cagr(facts: Sequence[FinancialFactDraft]) -> CalculationResult:
    """Calculate annual revenue CAGR with the actual elapsed fiscal intervals.

    Every intervening annual observation must be present, usable and comparable.
    Input order is immaterial; quarterly observations are explicitly excluded.
    """
    ordered = sorted(facts, key=lambda fact: (fact.fiscal_year, fact.fiscal_period_end))
    inputs = tuple(
        CalculationInput.from_fact(fact, StandardMetric.REVENUE) for fact in ordered
    )
    reasons = _input_reasons(inputs)
    intervals = ordered[-1].fiscal_year - ordered[0].fiscal_year if ordered else 0
    if len(ordered) < 2 or intervals == 0:
        reasons.append("insufficient_annual_observations")
    for fact in ordered:
        if fact.period != "FY":
            reasons.append("nonannual_series")
        reasons.extend(_period_reasons(fact))
    for prior, current in zip(ordered, ordered[1:]):
        reasons.extend(_comparison_reasons(current, prior))
    value = None
    if not reasons:
        earliest, latest = inputs[0].value, inputs[-1].value
        if earliest is not None and latest is not None:
            if earliest <= 0 or latest <= 0:
                reasons.append("nonpositive_cagr_endpoint")
            else:
                value = (latest / earliest) ** (1 / intervals) - 1
    return _result(
        "revenue.cagr.v1",
        inputs,
        "fraction",
        value,
        reasons,
        annual_intervals=intervals,
    )


def _income_ratio(
    fact: FinancialFactDraft,
    *,
    numerator: StandardMetric,
    denominator: StandardMetric,
    formula_id: str,
    unit: str,
) -> CalculationResult:
    inputs = (
        CalculationInput.from_fact(fact, numerator),
        CalculationInput.from_fact(fact, denominator),
    )
    reasons = _input_reasons(inputs)
    if fact.kind != FinancialFactKind.INCOME_STATEMENT:
        reasons.append("requires_income_statement")
    value = None
    top, bottom = inputs[0].value, inputs[1].value
    if bottom is not None and bottom <= 0:
        reasons.append(
            "nonpositive_revenue"
            if denominator == StandardMetric.REVENUE
            else "nonpositive_diluted_shares"
        )
    if not reasons and top is not None and bottom is not None:
        value = top / bottom
    return _result(
        formula_id,
        inputs,
        unit,
        value,
        reasons,
        currency=fact.currency if unit == "currency_per_share" else None,
    )


def calculate_margin(
    fact: FinancialFactDraft, *, metric: StandardMetric
) -> CalculationResult:
    """Calculate operating or net margin from the same income statement."""
    if metric not in {StandardMetric.OPERATING_INCOME, StandardMetric.NET_INCOME}:
        raise ValueError("Margin numerator must be operating income or net income")
    return _income_ratio(
        fact,
        numerator=metric,
        denominator=StandardMetric.REVENUE,
        formula_id=f"{metric}.margin.v1",
        unit="fraction",
    )


def calculate_margin_change(
    current: FinancialFactDraft,
    prior: FinancialFactDraft | None,
    *,
    metric: StandardMetric,
) -> CalculationResult:
    """Express a comparable year-over-year margin change in percentage points."""
    latest = calculate_margin(current, metric=metric)
    previous = calculate_margin(prior, metric=metric) if prior is not None else None
    inputs = (
        (*previous.inputs, *latest.inputs) if previous is not None else latest.inputs
    )
    reasons = [*latest.exclusion_reasons, *_comparison_reasons(current, prior)]
    value = None
    if previous is not None:
        reasons.extend(previous.exclusion_reasons)
        if not reasons and latest.value is not None and previous.value is not None:
            value = (latest.value - previous.value) * 100
    reasons.extend(_input_reasons(inputs))
    return _result(
        f"{metric}.margin_change.v1", inputs, "percentage_points", value, reasons
    )


def calculate_income_per_share(fact: FinancialFactDraft) -> CalculationResult:
    """Divide reported net income by same-period diluted weighted-average shares."""
    return _income_ratio(
        fact,
        numerator=StandardMetric.NET_INCOME,
        denominator=_SHARES,
        formula_id="net_income.per_diluted_share.v1",
        unit="currency_per_share",
    )


def calculate_income_per_share_growth(
    current: FinancialFactDraft, prior: FinancialFactDraft | None
) -> tuple[CalculationResult, CalculationResult]:
    """Calculate absolute and fractional changes in income per diluted share."""
    latest = calculate_income_per_share(current)
    previous = calculate_income_per_share(prior) if prior is not None else None
    inputs = (
        (*previous.inputs, *latest.inputs) if previous is not None else latest.inputs
    )
    reasons = [*latest.exclusion_reasons, *_comparison_reasons(current, prior)]
    if previous is not None:
        reasons.extend(previous.exclusion_reasons)
    reasons.extend(_input_reasons(inputs))
    absolute = None
    growth = None
    growth_reasons = reasons.copy()
    if (
        not reasons
        and previous is not None
        and previous.value is not None
        and latest.value is not None
    ):
        absolute = latest.value - previous.value
        if previous.value > 0:
            growth = latest.value / previous.value - 1
        else:
            growth_reasons.append("nonpositive_prior_value")
    return (
        _result(
            "net_income.per_diluted_share.absolute_change.v1",
            inputs,
            "currency_per_share",
            absolute,
            reasons,
            currency=current.currency,
        ),
        _result(
            "net_income.per_diluted_share.growth.v1",
            inputs,
            "fraction",
            growth,
            growth_reasons,
        ),
    )


def analyze_income_history(
    facts: Sequence[FinancialFactDraft],
) -> tuple[CalculationResult, ...]:
    """Analyze selected income statements, preserving every calculation gap.

    Pass detached ``MemoFactInputs.financial_drafts``; other statement kinds are
    ignored. Selection must identify one company and at most one income statement
    for each fiscal year/quarter. Missing prior observations produce exclusions,
    never comparisons to an adjacent quarter or a nonconsecutive fiscal year.
    """
    income_facts = [
        fact for fact in facts if fact.kind == FinancialFactKind.INCOME_STATEMENT
    ]
    if len({fact.symbol for fact in income_facts}) > 1:
        raise ValueError("Income history must identify one company")
    selected: dict[tuple[int, str], FinancialFactDraft] = {}
    for fact in income_facts:
        key = (fact.fiscal_year, fact.period)
        if key in selected:
            raise ValueError(f"Duplicate selected income period: {key}")
        selected[key] = fact
    results = []
    for fact in sorted(income_facts, key=lambda item: (item.fiscal_year, item.period)):
        prior = selected.get((fact.fiscal_year - 1, fact.period))
        for metric in (StandardMetric.REVENUE, StandardMetric.NET_INCOME, _SHARES):
            results.extend(calculate_growth(fact, prior, metric=metric))
        for metric in (StandardMetric.OPERATING_INCOME, StandardMetric.NET_INCOME):
            results.append(calculate_margin(fact, metric=metric))
            results.append(calculate_margin_change(fact, prior, metric=metric))
        results.append(calculate_income_per_share(fact))
        results.extend(calculate_income_per_share_growth(fact, prior))
    results.append(
        calculate_revenue_cagr([fact for fact in income_facts if fact.period == "FY"])
    )
    return tuple(results)
