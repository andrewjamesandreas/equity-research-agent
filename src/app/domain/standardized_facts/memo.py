"""Detached statement and quote inputs for the financial memo workflow."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from typing import Self

from pydantic import Field, JsonValue, model_validator

from app.domain.standardized_facts.drafts import (
    FinancialFactDraft,
    StandardizedFactDraft,
)
from app.domain.standardized_facts.metrics import (
    FinancialFactKind,
    FinancialPeriodBasis,
)

STATEMENT_KINDS = frozenset(
    {
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    }
)


def _statement_periods(
    drafts: Iterable[FinancialFactDraft],
) -> dict[tuple[int, str, date], dict[FinancialFactKind, FinancialFactDraft]]:
    groups: dict[tuple[int, str, date], dict[FinancialFactKind, FinancialFactDraft]] = (
        defaultdict(dict)
    )
    for draft in drafts:
        key = (draft.fiscal_year, draft.period, draft.fiscal_period_end.date())
        groups[key][draft.kind] = draft
    return groups


def has_matching_statement_period(drafts: Iterable[FinancialFactDraft]) -> bool:
    """Check for one reporting period with all three required statements."""
    return any(
        set(group) == STATEMENT_KINDS for group in _statement_periods(drafts).values()
    )


class QuoteFactDraft(StandardizedFactDraft):
    """Usable positive quote; unknown currency and source times stay unknown."""

    symbol: str = Field(min_length=1)
    market_price: float = Field(gt=0)
    currency: str | None = Field(default=None, min_length=1)
    source_observed_at: datetime | None = None
    mapping_metadata: dict[str, JsonValue] = Field(default_factory=dict)


class MemoCalculationGap(StandardizedFactDraft):
    """A period's explicit limitation for future cross-statement calculations."""

    fiscal_year: int
    period: str
    fiscal_period_end: date
    reason: str
    missing_statement_kinds: tuple[FinancialFactKind, ...] = ()


class MemoFactInputs(StandardizedFactDraft):
    """Selected statements and quote, independent of legacy DCF prerequisites."""

    financial_drafts: tuple[FinancialFactDraft, ...]
    quote: QuoteFactDraft

    @model_validator(mode="after")
    def require_matching_statements(self) -> Self:
        if any(draft.symbol != self.quote.symbol for draft in self.financial_drafts):
            raise ValueError("Statements and quote must identify the same company")
        if any(
            draft.period not in {"FY", "Q1", "Q2", "Q3", "Q4"}
            for draft in self.financial_drafts
        ):
            raise ValueError("Memo statements require annual or quarterly periods")
        if any(draft.kind not in STATEMENT_KINDS for draft in self.financial_drafts):
            raise ValueError("Memo inputs accept statement facts only")
        if not has_matching_statement_period(self.financial_drafts):
            raise ValueError(
                "At least one matching annual or quarterly statement period is required"
            )
        return self

    @property
    def calculation_gaps(self) -> tuple[MemoCalculationGap, ...]:
        """Report incomplete periods, incompatible currencies and unknown durations."""
        gaps = []
        for (year, period, end), group in sorted(
            _statement_periods(self.financial_drafts).items()
        ):
            reasons: list[tuple[str, tuple[FinancialFactKind, ...]]] = []
            missing = tuple(sorted(STATEMENT_KINDS - set(group)))
            if missing:
                reasons.append(("incomplete_statement_period", missing))
            currencies = {draft.currency for draft in group.values()}
            if None in currencies:
                reasons.append(("unknown_statement_currency", ()))
            if len(currencies - {None}) > 1:
                reasons.append(("incompatible_statement_currencies", ()))
            flows = [
                group[kind]
                for kind in (
                    FinancialFactKind.INCOME_STATEMENT,
                    FinancialFactKind.CASH_FLOW,
                )
                if kind in group
            ]
            if len(flows) == 2:
                intervals_known = all(
                    draft.duration_start is not None and draft.duration_end is not None
                    for draft in flows
                )
                if intervals_known:
                    if (flows[0].duration_start, flows[0].duration_end) != (
                        flows[1].duration_start,
                        flows[1].duration_end,
                    ):
                        reasons.append(("incompatible_flow_durations", ()))
                elif not (
                    period == "FY"
                    and all(
                        draft.period_basis == FinancialPeriodBasis.ANNUAL
                        and draft.duration_start is None
                        and draft.duration_end is None
                        for draft in flows
                    )
                ):
                    reasons.append(("unknown_flow_duration", ()))
            gaps.extend(
                MemoCalculationGap(
                    fiscal_year=year,
                    period=period,
                    fiscal_period_end=end,
                    reason=reason,
                    missing_statement_kinds=missing_kinds,
                )
                for reason, missing_kinds in reasons
            )
        return tuple(gaps)
