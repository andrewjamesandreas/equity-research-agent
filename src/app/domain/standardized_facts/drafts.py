"""Provider-neutral drafts for producing Silver Standardized Facts."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    FinancialPeriodBasis,
)


class StandardizedFactDraft(BaseModel):
    """Validation shared by all provider-neutral draft models."""

    model_config = ConfigDict(
        allow_inf_nan=False,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
    )


class FinancialFactDraft(StandardizedFactDraft):
    """One period-level financial Standardized Fact before persistence."""

    kind: FinancialFactKind
    symbol: str = Field(min_length=1)
    period: str = Field(min_length=1)
    fiscal_year: int
    fiscal_period_end: datetime = Field(
        description="Date on which the financial reporting period ended.",
    )
    filing_date: datetime | None = Field(
        default=None,
        description=(
            "Date on which the financial statement was filed. This is not "
            "available for derived datasets such as key metrics."
        ),
    )
    currency: str | None = Field(default=None, min_length=1)
    period_basis: FinancialPeriodBasis | None = None
    duration_start: datetime | None = None
    duration_end: datetime | None = None
    source_observed_at: datetime | None = None
    metric_units: dict[str, str] = Field(default_factory=dict)
    key_line_items: dict[str, int | float]
    ancillary_line_items: dict[str, JsonValue]
    mapping_metadata: dict[str, JsonValue]
