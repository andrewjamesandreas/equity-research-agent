"""Compatibility gaps at the detached memo input contract."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.domain.standardized_facts import (
    FinancialFactDraft,
    FinancialFactKind,
    FinancialPeriodBasis,
)
from app.domain.standardized_facts.memo import MemoFactInputs, QuoteFactDraft


def inputs_for(*, period="FY", currencies=("USD", "USD", "USD"), starts=(None, None)):
    statements = tuple(
        FinancialFactDraft(
            kind=kind,
            symbol="AAPL",
            period=period,
            fiscal_year=2025,
            fiscal_period_end=datetime(2025, 12, 31, tzinfo=timezone.utc),
            currency=currency,
            period_basis=FinancialPeriodBasis.POINT_IN_TIME
            if kind == FinancialFactKind.BALANCE_SHEET
            else FinancialPeriodBasis.ANNUAL,
            duration_start=start,
            duration_end=datetime(2025, 12, 31, tzinfo=timezone.utc) if start else None,
            key_line_items={},
            ancillary_line_items={},
            mapping_metadata={},
        )
        for kind, currency, start in zip(
            (
                FinancialFactKind.INCOME_STATEMENT,
                FinancialFactKind.BALANCE_SHEET,
                FinancialFactKind.CASH_FLOW,
            ),
            currencies,
            (starts[0], None, starts[1]),
            strict=True,
        )
    )
    return MemoFactInputs(
        financial_drafts=statements,
        quote=QuoteFactDraft(symbol="AAPL", market_price=100.0),
    )


def test_annual_flows_with_explicit_different_durations_have_a_gap():
    inputs = inputs_for(
        starts=(
            datetime(2025, 1, 1, tzinfo=timezone.utc),
            datetime(2025, 4, 1, tzinfo=timezone.utc),
        )
    )
    assert [gap.reason for gap in inputs.calculation_gaps] == [
        "incompatible_flow_durations"
    ]


@pytest.mark.parametrize(
    ("currencies", "reason"),
    [
        (("USD", "EUR", "USD"), "incompatible_statement_currencies"),
        ((None, "USD", "USD"), "unknown_statement_currency"),
    ],
)
def test_incompatible_or_unknown_currencies_have_explicit_gaps(currencies, reason):
    assert [
        gap.reason for gap in inputs_for(currencies=currencies).calculation_gaps
    ] == [reason]


def test_non_annual_non_quarterly_period_is_not_a_matching_period():
    with pytest.raises(ValidationError, match="annual or quarterly periods"):
        inputs_for(period="TTM")


def test_partially_reported_period_is_retained_with_its_missing_statement_kinds():
    complete = inputs_for(period="Q3")
    income = complete.financial_drafts[0].model_copy(update={"period": "Q4"})

    inputs = MemoFactInputs(
        financial_drafts=(*complete.financial_drafts, income), quote=complete.quote
    )

    gap = next(
        gap
        for gap in inputs.calculation_gaps
        if gap.reason == "incomplete_statement_period"
    )
    assert gap.period == "Q4"
    assert set(gap.missing_statement_kinds) == {
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    }


def test_memo_inputs_require_matching_statement_periods_and_quote_symbol():
    complete = inputs_for()
    income, balance, cash = complete.financial_drafts
    different_end = cash.model_copy(
        update={"fiscal_period_end": datetime(2025, 12, 30, tzinfo=timezone.utc)}
    )
    for incomplete in ((income, balance), (income, balance, different_end)):
        with pytest.raises(ValidationError, match="matching annual or quarterly"):
            MemoFactInputs(financial_drafts=incomplete, quote=complete.quote)
    with pytest.raises(ValidationError, match="same company"):
        MemoFactInputs(
            financial_drafts=complete.financial_drafts,
            quote=QuoteFactDraft(symbol="MSFT", market_price=100),
        )
