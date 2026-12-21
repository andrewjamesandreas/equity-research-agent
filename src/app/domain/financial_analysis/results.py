"""Versioned, detached calculation results with their exact fact inputs."""

from copy import deepcopy
from datetime import datetime
from math import isfinite

from pydantic import Field, JsonValue

from app.domain.standardized_facts.drafts import (
    FinancialFactDraft,
    StandardizedFactDraft,
)
from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    FinancialPeriodBasis,
    StandardMetric,
)


class CalculationInput(StandardizedFactDraft):
    """A scalar fact reference, retaining period, units and Bronze lineage."""

    symbol: str
    kind: FinancialFactKind
    metric: StandardMetric
    value: int | float | None
    unit: str | None
    currency: str | None
    fiscal_year: int
    period: str
    fiscal_period_end: datetime
    period_basis: FinancialPeriodBasis | None
    duration_start: datetime | None
    duration_end: datetime | None
    mapping_metadata: dict[str, JsonValue]
    exclusion_reasons: tuple[str, ...] = ()

    @classmethod
    def from_fact(
        cls, fact: FinancialFactDraft, metric: StandardMetric
    ) -> "CalculationInput":
        """Copy one selected metric without treating an absent value as zero."""
        value = fact.key_line_items.get(metric)
        reasons: tuple[str, ...] = ()
        if value is None:
            reasons = ("missing_value",)
        elif not isfinite(value):
            value = None
            reasons = ("nonfinite_input",)
        return cls(
            symbol=fact.symbol,
            kind=fact.kind,
            metric=metric,
            value=value,
            unit=fact.metric_units.get(metric),
            currency=fact.currency,
            fiscal_year=fact.fiscal_year,
            period=fact.period,
            fiscal_period_end=fact.fiscal_period_end,
            period_basis=fact.period_basis,
            duration_start=fact.duration_start,
            duration_end=fact.duration_end,
            mapping_metadata=deepcopy(fact.mapping_metadata),
            exclusion_reasons=reasons,
        )


class CalculationResult(StandardizedFactDraft):
    """A result or explicit exclusion; fractional ratios use 0.1 for 10%."""

    formula_id: str = Field(min_length=1)
    value: float | None
    unit: str
    currency: str | None = None
    inputs: tuple[CalculationInput, ...]
    exclusion_reasons: tuple[str, ...] = ()
    annual_intervals: int | None = Field(default=None, ge=0)
