"""Pure cash-flow, capital expenditure and liquidity analysis."""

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
    FinancialPeriodBasis,
    StandardMetric,
)
from app.domain.standardized_facts.ttm import TtmFactSnapshotDraft, TtmMetric


def _same_duration_reasons(
    cash_flow: FinancialFactDraft, income: FinancialFactDraft | None
) -> list[str]:
    reasons = _period_reasons(cash_flow)
    if cash_flow.kind != FinancialFactKind.CASH_FLOW:
        reasons.append("requires_cash_flow")
    if income is None:
        return [*reasons, "missing_income_statement"]
    if income.kind != FinancialFactKind.INCOME_STATEMENT:
        reasons.append("requires_income_statement")
    reasons.extend(_period_reasons(income))
    if (
        cash_flow.currency is not None
        and income.currency is not None
        and cash_flow.currency != income.currency
    ):
        reasons.append("currency_mismatch")
    if (
        cash_flow.fiscal_year,
        cash_flow.period,
        cash_flow.fiscal_period_end.date(),
    ) != (income.fiscal_year, income.period, income.fiscal_period_end.date()):
        reasons.append("incomparable_fiscal_periods")
    if cash_flow.period_basis != income.period_basis:
        reasons.append("incomparable_period_basis")
    if (cash_flow.duration_start, cash_flow.duration_end) != (
        income.duration_start,
        income.duration_end,
    ):
        reasons.append("incomparable_flow_duration")
    return reasons


def calculate_cash_conversion(
    cash_flow: FinancialFactDraft, income: FinancialFactDraft | None
) -> CalculationResult:
    """Divide operating cash flow by compatible positive reported net income."""
    inputs = (
        CalculationInput.from_fact(cash_flow, StandardMetric.OPERATING_CASH_FLOW),
    )
    if income is not None:
        inputs += (CalculationInput.from_fact(income, StandardMetric.NET_INCOME),)
    reasons = [*_input_reasons(inputs), *_same_duration_reasons(cash_flow, income)]
    value = None
    if income is not None:
        top, bottom = inputs[0].value, inputs[1].value
        if bottom is not None and bottom <= 0:
            reasons.append("nonpositive_net_income")
        if not reasons and top is not None and bottom is not None:
            value = top / bottom
    return _result(
        "operating_cash_flow.cash_conversion.v1", inputs, "fraction", value, reasons
    )


def calculate_fcf_reconciliation(
    cash_flow: FinancialFactDraft,
) -> tuple[CalculationResult, CalculationResult, CalculationResult]:
    """Return OCF plus signed capex, reported-minus-reconciled FCF, and spending.

    Reconciliation requires an explicit neutral ``capital_expenditure_sign``
    mapping annotation of ``outflow_negative``. Provider adapters establish that
    annotation from documented evidence; this module does not inspect providers.
    Reported FCF remains an input, never a replacement value. Positive capex is a
    signed cash inflow and does not support a positive capital-spending display.
    """
    inputs = tuple(
        CalculationInput.from_fact(cash_flow, metric)
        for metric in (
            StandardMetric.OPERATING_CASH_FLOW,
            StandardMetric.CAPITAL_EXPENDITURE,
            StandardMetric.FREE_CASH_FLOW,
        )
    )
    period_reasons = _period_reasons(cash_flow)
    if cash_flow.kind != FinancialFactKind.CASH_FLOW:
        period_reasons.append("requires_cash_flow")
    if cash_flow.mapping_metadata.get("capital_expenditure_sign") != "outflow_negative":
        period_reasons.append("unknown_capex_sign_convention")
    reasons = [*_input_reasons(inputs[:2]), *period_reasons]
    value = None
    ocf, capex, reported = (item.value for item in inputs)
    if not reasons and ocf is not None and capex is not None:
        value = ocf + capex
    discrepancy_reasons = [*_input_reasons(inputs), *period_reasons]
    discrepancy = None
    if not discrepancy_reasons and reported is not None and value is not None:
        discrepancy = reported - value
    spending_reasons = [*_input_reasons((inputs[1],)), *period_reasons]
    spending = None
    if capex is not None and capex > 0:
        spending_reasons.append("capex_is_not_outflow")
    if not spending_reasons and capex is not None:
        spending = -capex
    return (
        _result(
            "free_cash_flow.ocf_plus_signed_capex.v1",
            inputs[:2],
            "currency",
            value,
            reasons,
            currency=cash_flow.currency,
        ),
        _result(
            "free_cash_flow.reported_minus_reconciled.v1",
            inputs,
            "currency",
            discrepancy,
            discrepancy_reasons,
            currency=cash_flow.currency,
        ),
        _result(
            "capital_expenditure.spending.v1",
            (inputs[1],),
            "currency",
            spending,
            spending_reasons,
            currency=cash_flow.currency,
        ),
    )


def _balance_reasons(balance: FinancialFactDraft) -> list[str]:
    reasons = []
    if balance.kind != FinancialFactKind.BALANCE_SHEET:
        reasons.append("requires_balance_sheet")
    if balance.period_basis != FinancialPeriodBasis.POINT_IN_TIME:
        reasons.append("requires_point_in_time_balance")
    if balance.duration_start is not None or balance.duration_end is not None:
        reasons.append("incompatible_balance_duration")
    return reasons


def calculate_current_ratio(balance: FinancialFactDraft) -> CalculationResult:
    """Divide current assets by positive same-instant current liabilities."""
    inputs = tuple(
        CalculationInput.from_fact(balance, metric)
        for metric in (
            StandardMetric.TOTAL_CURRENT_ASSETS,
            StandardMetric.TOTAL_CURRENT_LIABILITIES,
        )
    )
    reasons = [*_input_reasons(inputs), *_balance_reasons(balance)]
    value = None
    assets, liabilities = inputs[0].value, inputs[1].value
    if liabilities is not None and liabilities <= 0:
        reasons.append("nonpositive_current_liabilities")
    if not reasons and assets is not None and liabilities is not None:
        value = assets / liabilities
    return _result("liquidity.current_ratio.v1", inputs, "fraction", value, reasons)


def calculate_fcf_per_share(
    cash_flow: FinancialFactDraft, income: FinancialFactDraft | None
) -> CalculationResult:
    """Divide reported FCF by compatible positive diluted weighted-average shares."""
    inputs = (CalculationInput.from_fact(cash_flow, StandardMetric.FREE_CASH_FLOW),)
    if income is not None:
        inputs += (
            CalculationInput.from_fact(
                income, StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES
            ),
        )
    reasons = [*_input_reasons(inputs), *_same_duration_reasons(cash_flow, income)]
    value = None
    if income is not None:
        fcf, shares = inputs[0].value, inputs[1].value
        if not reasons and fcf is not None and shares is not None:
            value = fcf / shares
    return _result(
        "free_cash_flow.per_diluted_share.v1",
        inputs,
        "currency_per_share",
        value,
        reasons,
        currency=cash_flow.currency,
    )


def calculate_balance_change(
    current: FinancialFactDraft,
    prior: FinancialFactDraft | None,
    *,
    metric: StandardMetric,
) -> CalculationResult:
    """Return the absolute annual or same-quarter year-over-year debt/cash change."""
    if metric not in {StandardMetric.TOTAL_DEBT, StandardMetric.TOTAL_CASH}:
        raise ValueError("Balance change requires total debt or total cash")
    inputs = tuple(
        CalculationInput.from_fact(fact, metric)
        for fact in (prior, current)
        if fact is not None
    )
    reasons = [*_input_reasons(inputs), *_balance_reasons(current)]
    value = None
    if prior is None:
        reasons.append("missing_prior_period")
    else:
        reasons.extend(_balance_reasons(prior))
        if current.fiscal_year != prior.fiscal_year + 1:
            reasons.append("nonconsecutive_fiscal_years")
        if current.period != prior.period or current.period not in {
            "FY",
            "Q1",
            "Q2",
            "Q3",
            "Q4",
        }:
            reasons.append("incomparable_fiscal_periods")
        days = (current.fiscal_period_end.date() - prior.fiscal_period_end.date()).days
        if not 350 <= days <= 380:
            reasons.append("incomparable_period_ends")
        if not reasons and inputs[0].value is not None and inputs[1].value is not None:
            value = inputs[1].value - inputs[0].value
    return _result(
        f"{metric}.absolute_change.v1",
        inputs,
        "currency",
        value,
        reasons,
        currency=current.currency,
    )


def analyze_cash_flow_history(
    facts: Sequence[FinancialFactDraft],
) -> tuple[CalculationResult, ...]:
    """Analyze selected cash flows and balances, retaining every explicit gap.

    Pass detached ``MemoFactInputs.financial_drafts`` for one company, with at
    most one statement of each kind per fiscal period. Cross-statement formulas
    use matching income periods. Balance changes use consecutive annual or
    same-quarter year-over-year snapshots; they do not describe flow durations.
    """
    statements = [
        fact
        for fact in facts
        if fact.kind
        in {
            FinancialFactKind.INCOME_STATEMENT,
            FinancialFactKind.BALANCE_SHEET,
            FinancialFactKind.CASH_FLOW,
        }
    ]
    if len({fact.symbol for fact in statements}) > 1:
        raise ValueError("Cash-flow history must identify one company")
    selected: dict[tuple[FinancialFactKind, int, str], FinancialFactDraft] = {}
    for fact in statements:
        key = (fact.kind, fact.fiscal_year, fact.period)
        if key in selected:
            raise ValueError(f"Duplicate selected statement period: {key}")
        selected[key] = fact
    results = []
    for fact in sorted(
        statements, key=lambda item: (item.fiscal_year, item.period, item.kind)
    ):
        if fact.kind == FinancialFactKind.CASH_FLOW:
            income = selected.get(
                (FinancialFactKind.INCOME_STATEMENT, fact.fiscal_year, fact.period)
            )
            results.append(calculate_cash_conversion(fact, income))
            results.extend(calculate_fcf_reconciliation(fact))
            results.append(calculate_fcf_per_share(fact, income))
        elif fact.kind == FinancialFactKind.BALANCE_SHEET:
            prior = selected.get(
                (FinancialFactKind.BALANCE_SHEET, fact.fiscal_year - 1, fact.period)
            )
            results.append(calculate_current_ratio(fact))
            for metric in (StandardMetric.TOTAL_DEBT, StandardMetric.TOTAL_CASH):
                results.append(calculate_balance_change(fact, prior, metric=metric))
    return tuple(results)


def retain_capital_return_context(
    snapshots: Sequence[TtmFactSnapshotDraft],
) -> tuple[TtmFactSnapshotDraft, ...]:
    """Copy provider ROIC/ROCE context without calculating or redefining returns.

    Values, missing/invalid statuses, definitions, observed time, source row and
    Bronze snapshot identity remain unchanged. Acquisition gaps are retained.
    """
    metrics = {
        TtmMetric.RETURN_ON_INVESTED_CAPITAL,
        TtmMetric.RETURN_ON_CAPITAL_EMPLOYED,
    }
    return tuple(
        snapshot.model_copy(
            deep=True,
            update={
                "measures": tuple(
                    measure.model_copy(deep=True)
                    for measure in snapshot.measures
                    if measure.metric in metrics
                )
            },
        )
        for snapshot in snapshots
    )
