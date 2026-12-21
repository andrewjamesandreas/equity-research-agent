"""Canonical metric vocabulary for Standardized Facts."""

from enum import StrEnum


class FinancialFactKind(StrEnum):
    """Canonical financial Standardized Fact targets."""

    KEY_METRICS = "key_metrics"
    INCOME_STATEMENT = "income_statement"
    BALANCE_SHEET = "balance_sheet"
    CASH_FLOW = "cash_flow"


class FinancialPeriodBasis(StrEnum):
    """Known duration semantics, independent of a fiscal period label."""

    ANNUAL = "annual"
    DISCRETE_QUARTER = "discrete_quarter"
    YEAR_TO_DATE = "year_to_date"
    POINT_IN_TIME = "point_in_time"


class StandardMetric(StrEnum):
    """Canonical scalar metrics in Silver Standardized Facts."""

    REVENUE = "revenue"
    COST_OF_REVENUE = "cost_of_revenue"
    GROSS_PROFIT = "gross_profit"
    EBITDA = "ebitda"
    OPERATING_INCOME = "operating_income"
    NET_INCOME = "net_income"
    INTEREST_EXPENSE = "interest_expense"
    TOTAL_CURRENT_ASSETS = "total_current_assets"
    TOTAL_NON_CURRENT_ASSETS = "total_non_current_assets"
    TOTAL_ASSETS = "total_assets"
    TOTAL_CASH = "total_cash"
    TOTAL_DEBT = "total_debt"
    NET_DEBT = "net_debt"
    TOTAL_EQUITY = "total_equity"
    TOTAL_LIABILITIES = "total_liabilities"
    TOTAL_CURRENT_LIABILITIES = "total_current_liabilities"
    TOTAL_NON_CURRENT_LIABILITIES = "total_non_current_liabilities"
    OPERATING_CASH_FLOW = "operating_cash_flow"
    CAPITAL_EXPENDITURE = "capital_expenditure"
    FREE_CASH_FLOW = "free_cash_flow"
    MARKET_CAP = "market_cap"
    SHARES_OUTSTANDING = "shares_outstanding"
    DILUTED_WEIGHTED_AVERAGE_SHARES = "diluted_weighted_average_shares"
