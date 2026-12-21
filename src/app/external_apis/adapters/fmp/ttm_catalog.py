"""Versioned FMP TTM fields; provider definitions are retained, never recomputed."""

from dataclasses import dataclass

from app.domain.standardized_facts.ttm import TtmMetric, TtmUnit

CATALOG_VERSION = "fmp-key-metrics-ttm/v1"
SAMPLE_SOURCE = (
    "https://site.financialmodelingprep.com/developer/docs/stable/key-metrics-ttm"
)
FORMULA_SOURCE = "https://site.financialmodelingprep.com/developer/docs/formula"
FAQ_SOURCE = "https://site.financialmodelingprep.com/faqs?code=statements"


@dataclass(frozen=True)
class TtmFieldDefinition:
    metric: TtmMetric
    unit: TtmUnit
    definition: str
    definition_source: str = SAMPLE_SOURCE
    eligibility_rule: str = "finite_same_definition_compatible_units"
    comparison_direction: str = "context_dependent"


# Explicit names prevent provider additions from silently entering comparisons.
TTM_FIELDS = {
    "marketCap": TtmFieldDefinition(
        TtmMetric.MARKET_CAP,
        TtmUnit.CURRENCY,
        "Provider market capitalization; currency and size comparability require separate verification.",
    ),
    "enterpriseValueTTM": TtmFieldDefinition(
        TtmMetric.ENTERPRISE_VALUE,
        TtmUnit.CURRENCY,
        "Market capitalization minus cash and cash equivalents plus total debt.",
        FORMULA_SOURCE,
    ),
    "evToSalesTTM": TtmFieldDefinition(
        TtmMetric.ENTERPRISE_VALUE_TO_REVENUE,
        TtmUnit.MULTIPLE,
        "Enterprise value / revenue.",
        FORMULA_SOURCE,
        "positive_finite_same_definition",
        "lower_with_context",
    ),
    "evToOperatingCashFlowTTM": TtmFieldDefinition(
        TtmMetric.ENTERPRISE_VALUE_TO_OPERATING_CASH_FLOW,
        TtmUnit.MULTIPLE,
        "Enterprise value / operating cash flow.",
        FORMULA_SOURCE,
        "positive_finite_same_definition",
        "lower_with_context",
    ),
    "evToFreeCashFlowTTM": TtmFieldDefinition(
        TtmMetric.ENTERPRISE_VALUE_TO_FREE_CASH_FLOW,
        TtmUnit.MULTIPLE,
        "Provider enterprise value / free cash flow; not inverse equity FCF yield; "
        "the denominator is not substituted with FCFF.",
        eligibility_rule="positive_finite_same_definition",
        comparison_direction="lower_with_context",
    ),
    "evToEBITDATTM": TtmFieldDefinition(
        TtmMetric.ENTERPRISE_VALUE_TO_EBITDA,
        TtmUnit.MULTIPLE,
        "Enterprise value / EBITDA.",
        FORMULA_SOURCE,
        "positive_finite_same_definition",
        "lower_with_context",
    ),
    "netDebtToEBITDATTM": TtmFieldDefinition(
        TtmMetric.NET_DEBT_TO_EBITDA,
        TtmUnit.RATIO,
        "Total debt minus cash and cash equivalents, divided by EBITDA; signed net debt is retained.",
        FORMULA_SOURCE,
    ),
    "currentRatioTTM": TtmFieldDefinition(
        TtmMetric.CURRENT_RATIO,
        TtmUnit.RATIO,
        "Current assets / current liabilities.",
        FORMULA_SOURCE,
    ),
    "incomeQualityTTM": TtmFieldDefinition(
        TtmMetric.INCOME_QUALITY,
        TtmUnit.RATIO,
        "Operating cash flow / net income; denominator comparability requires context.",
        FORMULA_SOURCE,
    ),
    "grahamNumberTTM": TtmFieldDefinition(
        TtmMetric.GRAHAM_NUMBER,
        TtmUnit.CURRENCY_PER_SHARE,
        "Square root of 22.5 times earnings per share times book value per share.",
        FAQ_SOURCE,
    ),
    "grahamNetNetTTM": TtmFieldDefinition(
        TtmMetric.GRAHAM_NET_NET,
        TtmUnit.CURRENCY_PER_SHARE,
        "Cash + short-term investments + 0.75 receivables + 0.5 inventory - liabilities, divided by shares.",
        FAQ_SOURCE,
    ),
    "taxBurdenTTM": TtmFieldDefinition(
        TtmMetric.TAX_BURDEN,
        TtmUnit.RATIO,
        "Provider tax burden ratio; endpoint sample does not specify its underlying derivation.",
    ),
    "interestBurdenTTM": TtmFieldDefinition(
        TtmMetric.INTEREST_BURDEN,
        TtmUnit.RATIO,
        "Provider interest burden ratio; endpoint sample does not specify its underlying derivation.",
    ),
    "workingCapitalTTM": TtmFieldDefinition(
        TtmMetric.WORKING_CAPITAL,
        TtmUnit.CURRENCY,
        "Total current assets minus total current liabilities; negative values retained.",
        FORMULA_SOURCE,
    ),
    "investedCapitalTTM": TtmFieldDefinition(
        TtmMetric.INVESTED_CAPITAL,
        TtmUnit.CURRENCY,
        "Provider invested capital; endpoint sample does not specify its underlying derivation.",
    ),
    "returnOnAssetsTTM": TtmFieldDefinition(
        TtmMetric.RETURN_ON_ASSETS,
        TtmUnit.RATIO,
        "Net income / total assets.",
        FORMULA_SOURCE,
    ),
    "operatingReturnOnAssetsTTM": TtmFieldDefinition(
        TtmMetric.OPERATING_RETURN_ON_ASSETS,
        TtmUnit.RATIO,
        "Provider operating return on assets; endpoint sample does not specify its underlying derivation.",
    ),
    "returnOnTangibleAssetsTTM": TtmFieldDefinition(
        TtmMetric.RETURN_ON_TANGIBLE_ASSETS,
        TtmUnit.RATIO,
        "Net income / (total assets minus intangible assets).",
        FORMULA_SOURCE,
    ),
    "returnOnEquityTTM": TtmFieldDefinition(
        TtmMetric.RETURN_ON_EQUITY,
        TtmUnit.RATIO,
        "Net income / stockholders' equity; denominator comparability requires context.",
        FORMULA_SOURCE,
    ),
    "returnOnInvestedCapitalTTM": TtmFieldDefinition(
        TtmMetric.RETURN_ON_INVESTED_CAPITAL,
        TtmUnit.RATIO,
        "Provider ROIC: after-tax operating profit / (equity + noncurrent liabilities + short-term debt + current capital leases).",
        FORMULA_SOURCE,
    ),
    "returnOnCapitalEmployedTTM": TtmFieldDefinition(
        TtmMetric.RETURN_ON_CAPITAL_EMPLOYED,
        TtmUnit.RATIO,
        "Provider ROCE retained under FMP's published capital-employed definition; no local reconstruction.",
        FORMULA_SOURCE,
    ),
    "earningsYieldTTM": TtmFieldDefinition(
        TtmMetric.EARNINGS_YIELD,
        TtmUnit.YIELD,
        "Earnings per share / price; fractional equity earnings yield.",
        FORMULA_SOURCE,
    ),
    "freeCashFlowYieldTTM": TtmFieldDefinition(
        TtmMetric.EQUITY_FREE_CASH_FLOW_YIELD,
        TtmUnit.YIELD,
        "Free cash flow / market capitalization; equity FCF yield, not inverse enterprise EV/FCF and not FCFF yield.",
        FORMULA_SOURCE,
    ),
    "capexToOperatingCashFlowTTM": TtmFieldDefinition(
        TtmMetric.CAPEX_TO_OPERATING_CASH_FLOW,
        TtmUnit.RATIO,
        "Provider capex / operating cash flow ratio; supplied sign convention retained.",
    ),
    "capexToDepreciationTTM": TtmFieldDefinition(
        TtmMetric.CAPEX_TO_DEPRECIATION,
        TtmUnit.RATIO,
        "Provider capex / depreciation ratio; supplied sign convention retained.",
    ),
    "capexToRevenueTTM": TtmFieldDefinition(
        TtmMetric.CAPEX_TO_REVENUE,
        TtmUnit.RATIO,
        "Provider capex / revenue ratio; supplied sign convention retained.",
    ),
    "salesGeneralAndAdministrativeToRevenueTTM": TtmFieldDefinition(
        TtmMetric.SALES_GENERAL_ADMINISTRATIVE_TO_REVENUE,
        TtmUnit.RATIO,
        "Sales, general and administrative expense / revenue.",
        FORMULA_SOURCE,
    ),
    "researchAndDevelopementToRevenueTTM": TtmFieldDefinition(
        TtmMetric.RESEARCH_DEVELOPMENT_TO_REVENUE,
        TtmUnit.RATIO,
        "Provider research and development / revenue ratio; source spelling retained in lineage.",
    ),
    "stockBasedCompensationToRevenueTTM": TtmFieldDefinition(
        TtmMetric.STOCK_COMPENSATION_TO_REVENUE,
        TtmUnit.RATIO,
        "Provider stock-based compensation / revenue ratio.",
    ),
    "intangiblesToTotalAssetsTTM": TtmFieldDefinition(
        TtmMetric.INTANGIBLES_TO_TOTAL_ASSETS,
        TtmUnit.RATIO,
        "Provider intangible assets / total assets ratio.",
    ),
    "averageReceivablesTTM": TtmFieldDefinition(
        TtmMetric.AVERAGE_RECEIVABLES,
        TtmUnit.CURRENCY,
        "Average of current and prior accounts receivable.",
        FORMULA_SOURCE,
    ),
    "averagePayablesTTM": TtmFieldDefinition(
        TtmMetric.AVERAGE_PAYABLES,
        TtmUnit.CURRENCY,
        "Provider average accounts payable; endpoint sample does not specify averaging observations.",
    ),
    "averageInventoryTTM": TtmFieldDefinition(
        TtmMetric.AVERAGE_INVENTORY,
        TtmUnit.CURRENCY,
        "Provider average inventory; endpoint sample does not specify averaging observations.",
    ),
    "daysOfSalesOutstandingTTM": TtmFieldDefinition(
        TtmMetric.DAYS_SALES_OUTSTANDING,
        TtmUnit.DAYS,
        "Average opening/closing accounts receivable / (revenue / 365).",
        FORMULA_SOURCE,
    ),
    "daysOfPayablesOutstandingTTM": TtmFieldDefinition(
        TtmMetric.DAYS_PAYABLES_OUTSTANDING,
        TtmUnit.DAYS,
        "Average opening/closing accounts payable / (cost of goods sold / 365).",
        FORMULA_SOURCE,
    ),
    "daysOfInventoryOutstandingTTM": TtmFieldDefinition(
        TtmMetric.DAYS_INVENTORY_OUTSTANDING,
        TtmUnit.DAYS,
        "Average opening/closing inventory / (cost of goods sold / 365).",
        FORMULA_SOURCE,
    ),
    "operatingCycleTTM": TtmFieldDefinition(
        TtmMetric.OPERATING_CYCLE,
        TtmUnit.DAYS,
        "Days sales outstanding plus days inventory outstanding.",
        FORMULA_SOURCE,
    ),
    "cashConversionCycleTTM": TtmFieldDefinition(
        TtmMetric.CASH_CONVERSION_CYCLE,
        TtmUnit.DAYS,
        "Provider cash conversion cycle in days, including meaningful negatives; supplied value retained. FMP formula page displays a payables addition, so do not reconstruct or infer a universal ranking.",
        FORMULA_SOURCE,
    ),
    "freeCashFlowToEquityTTM": TtmFieldDefinition(
        TtmMetric.FREE_CASH_FLOW_TO_EQUITY,
        TtmUnit.CURRENCY,
        "Provider free cash flow to equity (FCFE), distinct from FCFF and the FCF yield numerator; endpoint sample does not specify derivation.",
    ),
    "freeCashFlowToFirmTTM": TtmFieldDefinition(
        TtmMetric.FREE_CASH_FLOW_TO_FIRM,
        TtmUnit.CURRENCY,
        "Provider free cash flow to firm (FCFF), distinct from FCFE; never substituted into EV/FCF or equity FCF yield.",
    ),
    "tangibleAssetValueTTM": TtmFieldDefinition(
        TtmMetric.TANGIBLE_ASSET_VALUE,
        TtmUnit.CURRENCY,
        "Total assets minus intangible assets minus total liabilities.",
        FORMULA_SOURCE,
    ),
    "netCurrentAssetValueTTM": TtmFieldDefinition(
        TtmMetric.NET_CURRENT_ASSET_VALUE,
        TtmUnit.CURRENCY,
        "Total current assets minus total liabilities.",
        FORMULA_SOURCE,
    ),
}
