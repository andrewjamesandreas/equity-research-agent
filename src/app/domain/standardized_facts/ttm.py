"""Provider-neutral TTM facts without invented fiscal periods or currency."""

from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.standardized_facts.drafts import StandardizedFactDraft
from app.domain.financial_payloads import ProviderIdentity, TtmAcquisitionStatus


class TtmMetric(StrEnum):
    """Canonical vocabulary for provider-supplied trailing snapshot measures."""

    MARKET_CAP = "market_cap"
    ENTERPRISE_VALUE = "enterprise_value"
    ENTERPRISE_VALUE_TO_REVENUE = "enterprise_value_to_revenue"
    ENTERPRISE_VALUE_TO_OPERATING_CASH_FLOW = "enterprise_value_to_operating_cash_flow"
    ENTERPRISE_VALUE_TO_FREE_CASH_FLOW = "enterprise_value_to_free_cash_flow"
    ENTERPRISE_VALUE_TO_EBITDA = "enterprise_value_to_ebitda"
    NET_DEBT_TO_EBITDA = "net_debt_to_ebitda"
    CURRENT_RATIO = "current_ratio"
    INCOME_QUALITY = "income_quality"
    GRAHAM_NUMBER = "graham_number"
    GRAHAM_NET_NET = "graham_net_net"
    TAX_BURDEN = "tax_burden"
    INTEREST_BURDEN = "interest_burden"
    WORKING_CAPITAL = "working_capital"
    INVESTED_CAPITAL = "invested_capital"
    RETURN_ON_ASSETS = "return_on_assets"
    OPERATING_RETURN_ON_ASSETS = "operating_return_on_assets"
    RETURN_ON_TANGIBLE_ASSETS = "return_on_tangible_assets"
    RETURN_ON_EQUITY = "return_on_equity"
    RETURN_ON_INVESTED_CAPITAL = "return_on_invested_capital"
    RETURN_ON_CAPITAL_EMPLOYED = "return_on_capital_employed"
    EARNINGS_YIELD = "earnings_yield"
    EQUITY_FREE_CASH_FLOW_YIELD = "equity_free_cash_flow_yield"
    CAPEX_TO_OPERATING_CASH_FLOW = "capex_to_operating_cash_flow"
    CAPEX_TO_DEPRECIATION = "capex_to_depreciation"
    CAPEX_TO_REVENUE = "capex_to_revenue"
    SALES_GENERAL_ADMINISTRATIVE_TO_REVENUE = "sales_general_administrative_to_revenue"
    RESEARCH_DEVELOPMENT_TO_REVENUE = "research_development_to_revenue"
    STOCK_COMPENSATION_TO_REVENUE = "stock_compensation_to_revenue"
    INTANGIBLES_TO_TOTAL_ASSETS = "intangibles_to_total_assets"
    AVERAGE_RECEIVABLES = "average_receivables"
    AVERAGE_PAYABLES = "average_payables"
    AVERAGE_INVENTORY = "average_inventory"
    DAYS_SALES_OUTSTANDING = "days_sales_outstanding"
    DAYS_PAYABLES_OUTSTANDING = "days_payables_outstanding"
    DAYS_INVENTORY_OUTSTANDING = "days_inventory_outstanding"
    OPERATING_CYCLE = "operating_cycle"
    CASH_CONVERSION_CYCLE = "cash_conversion_cycle"
    FREE_CASH_FLOW_TO_EQUITY = "free_cash_flow_to_equity"
    FREE_CASH_FLOW_TO_FIRM = "free_cash_flow_to_firm"
    TANGIBLE_ASSET_VALUE = "tangible_asset_value"
    NET_CURRENT_ASSET_VALUE = "net_current_asset_value"


class TtmUnit(StrEnum):
    MULTIPLE = "multiple"
    RATIO = "ratio"
    YIELD = "yield"
    DAYS = "days"
    CURRENCY = "currency"
    CURRENCY_PER_SHARE = "currency_per_share"


class TtmMeasureStatus(StrEnum):
    AVAILABLE = "available"
    MISSING = "missing"
    INVALID = "invalid"
    UNSUPPORTED = "unsupported"


class TtmMeasure(StandardizedFactDraft):
    """One source field, its semantics, and independent comparison eligibility.

    Ratios and yields use the provider's fractional scale; display as percentages
    only at presentation. Direction is contextual and never a quality ranking.
    """

    metric: TtmMetric | None
    source_field: str = Field(min_length=1)
    unit: TtmUnit | None
    value: int | float | None
    status: TtmMeasureStatus
    reason: str | None
    definition: str | None
    definition_source: str | None
    eligibility_rule: str | None
    comparison_direction: str | None
    comparison_eligible: bool
    comparison_reason: str | None

    @model_validator(mode="after")
    def validate_availability(self) -> Self:
        if self.status == TtmMeasureStatus.AVAILABLE:
            if self.value is None or isinstance(self.value, bool):
                raise ValueError("Available TTM measures require a finite number")
            if self.metric is None or self.unit is None or self.reason is not None:
                raise ValueError("Available TTM measures require catalog semantics")
        elif self.value is not None or self.reason is None:
            raise ValueError("Unusable TTM measures require a reason and no value")
        if self.comparison_eligible:
            if self.status != TtmMeasureStatus.AVAILABLE or self.comparison_reason:
                raise ValueError("Eligible comparisons require available metrics")
        elif self.comparison_reason is None:
            raise ValueError("Excluded comparisons require a reason")
        return self


class TtmFactSnapshotDraft(StandardizedFactDraft):
    """One interpreted Bronze row or explicit empty/failed acquisition outcome."""

    bronze_snapshot_id: int = Field(gt=0)
    provider: ProviderIdentity
    dataset: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    catalog_version: str = Field(min_length=1)
    source_row_index: int = Field(ge=-1)
    source_observed_at: datetime | None
    acquisition_status: TtmAcquisitionStatus
    currency: str | None = None
    reporting_period_end: datetime | None = None
    measures: tuple[TtmMeasure, ...]
    unavailable_reason: str | None = None


class SavedTtmFactSnapshot(TtmFactSnapshotDraft):
    """Detached Silver identity scoped to exactly one ResearchJob."""

    id: int = Field(gt=0)
    research_job_id: UUID
