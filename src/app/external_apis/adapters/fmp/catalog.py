"""Authoritative FMP endpoint and interpretation vocabulary."""

from enum import StrEnum

from app.domain.standardized_facts import FinancialFactKind
from app.domain.standardized_facts import StandardMetric


class FMPDataset(StrEnum):
    """Financial Modeling Prep provider-native dataset names."""

    KEY_METRICS = "key-metrics"
    KEY_METRICS_TTM = "key-metrics-ttm"
    INCOME_STATEMENT = "income-statement"
    BALANCE_SHEET_STATEMENT = "balance-sheet-statement"
    CASH_FLOW_STATEMENT = "cash-flow-statement"
    MARKET_RISK_PREMIUM = "market-risk-premium"
    TREASURY_RATES = "treasury-rates"
    QUOTE = "quote"
    PROFILE = "profile"
    STOCK_PEERS = "stock-peers"


FMP_FINANCIAL_KIND_BY_DATASET = {
    FMPDataset.INCOME_STATEMENT: FinancialFactKind.INCOME_STATEMENT,
    FMPDataset.BALANCE_SHEET_STATEMENT: FinancialFactKind.BALANCE_SHEET,
    FMPDataset.CASH_FLOW_STATEMENT: FinancialFactKind.CASH_FLOW,
}
FMP_STATEMENT_DATASETS = (
    FMPDataset.INCOME_STATEMENT,
    FMPDataset.BALANCE_SHEET_STATEMENT,
    FMPDataset.CASH_FLOW_STATEMENT,
)
# Legacy dataset enum values remain readable in retained Bronze evidence.
# Only memo datasets have active request paths.
FMP_ENDPOINT_PATH_BY_DATASET = {
    dataset: str(dataset)
    for dataset in (*FMP_STATEMENT_DATASETS, FMPDataset.KEY_METRICS_TTM)
}
FMP_ENDPOINT_PATH_BY_DATASET[FMPDataset.QUOTE] = "quote/"

FMP_FINANCIAL_SOURCE_MAP = {
    "revenue": StandardMetric.REVENUE,
    "costOfRevenue": StandardMetric.COST_OF_REVENUE,
    "grossProfit": StandardMetric.GROSS_PROFIT,
    "ebitda": StandardMetric.EBITDA,
    "operatingIncome": StandardMetric.OPERATING_INCOME,
    "netIncome": StandardMetric.NET_INCOME,
    "interestExpense": StandardMetric.INTEREST_EXPENSE,
    "totalCurrentAssets": StandardMetric.TOTAL_CURRENT_ASSETS,
    "totalNonCurrentAssets": StandardMetric.TOTAL_NON_CURRENT_ASSETS,
    "totalAssets": StandardMetric.TOTAL_ASSETS,
    "cashAndCashEquivalents": StandardMetric.TOTAL_CASH,
    "totalDebt": StandardMetric.TOTAL_DEBT,
    "netDebt": StandardMetric.NET_DEBT,
    "totalEquity": StandardMetric.TOTAL_EQUITY,
    "totalLiabilities": StandardMetric.TOTAL_LIABILITIES,
    "totalCurrentLiabilities": StandardMetric.TOTAL_CURRENT_LIABILITIES,
    "totalNonCurrentLiabilities": StandardMetric.TOTAL_NON_CURRENT_LIABILITIES,
    "operatingCashFlow": StandardMetric.OPERATING_CASH_FLOW,
    "capitalExpenditure": StandardMetric.CAPITAL_EXPENDITURE,
    "freeCashFlow": StandardMetric.FREE_CASH_FLOW,
    "marketCap": StandardMetric.MARKET_CAP,
    "weightedAverageShsOut": StandardMetric.SHARES_OUTSTANDING,
    "weightedAverageShsOutDil": StandardMetric.DILUTED_WEIGHTED_AVERAGE_SHARES,
}
