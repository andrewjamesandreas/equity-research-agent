"""Resolve optional memo charts exclusively from the selected financial publication."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from markdown_it import MarkdownIt
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    ValidationError,
    field_validator,
)

from app.domain.financial_analysis import display_units, results
from app.domain.standardized_facts import drafts, metrics as fact_metrics
from app.domain import financial_analysis_sets
from app.domain.contract_types import NonBlankText

_ID = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
ChartID = Annotated[str, Field(pattern=f"^{_ID}$", max_length=64)]
ChartType = Literal["line", "grouped_bar"]
_MARKER = re.compile(r"\[\[chart:(" + _ID + r")\]\]")
# Also recognise broken chart-only paragraphs so they can be omitted cleanly.
_MARKER_LIKE = re.compile(r"\[\[chart:(?:[^\[\]\n]*\]\]|[\w.:-]*\]?)")
_MARKDOWN = MarkdownIt("commonmark").enable("table")


class _ChartModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class _ChartHeader(_ChartModel):
    id: ChartID
    type: ChartType
    caption: Annotated[NonBlankText, Field(max_length=1000)]

    @field_validator("caption")
    @classmethod
    def plain_caption(cls, value: str) -> str:
        """Keep chart captions plain text, with evidence attached to points."""
        if "[[" in value or "]]" in value:
            raise ValueError("Chart captions must not include marker syntax")
        return value


class MemoChartSpec(_ChartHeader):
    """The writer selects fields and evidence, never coordinates or numbers."""

    metrics: Annotated[tuple[NonBlankText, ...], Field(min_length=1, max_length=8)]
    evidence_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=64)]


class MemoChartPoint(_ChartModel):
    """A period and scalar copied from its permitted evidence reference."""

    period: NonBlankText
    period_end: date
    value: StrictInt | StrictFloat
    evidence_id: UUID


class MemoChartSeries(_ChartModel):
    """Chronological saved values for one metric or versioned formula."""

    metric: NonBlankText
    points: tuple[MemoChartPoint, ...]


class ResolvedMemoChart(_ChartHeader):
    """Application-owned series sharing the same periods, units and currency."""

    unit: NonBlankText
    currency: str | None
    series: tuple[MemoChartSeries, ...]

    @property
    def evidence_ids(self) -> tuple[UUID, ...]:
        """Unique evidence behind the chart's points, in first-appearance order."""
        return tuple(
            dict.fromkeys(
                point.evidence_id for series in self.series for point in series.points
            )
        )


def parse_chart_specs(raw: object) -> tuple[MemoChartSpec, ...]:
    """Discard invalid optional entries and every definition of a repeated ID."""
    if not isinstance(raw, (list, tuple)):
        return ()
    entries = [
        entry.model_dump() if isinstance(entry, MemoChartSpec) else entry
        for entry in raw
        if isinstance(entry, (dict, MemoChartSpec))
    ]
    counts = Counter(
        entry["id"] for entry in entries if isinstance(entry.get("id"), str)
    )
    result = []
    for entry in entries:
        chart_id = entry.get("id")
        if not isinstance(chart_id, str) or counts[chart_id] != 1:
            continue
        try:
            result.append(MemoChartSpec.model_validate(entry))
        except ValidationError:
            continue
        if len(result) == 8:
            break
    return tuple(result)


@dataclass(frozen=True)
class _Period:
    label: str
    end: date
    symbol: str
    basis: fact_metrics.FinancialPeriodBasis
    frequency: str


def _period(item: results.CalculationInput | drafts.FinancialFactDraft) -> _Period:
    """Identify comparable fiscal observations and decline unknown flow durations."""
    basis = item.period_basis
    p = item.period
    if p == "FY" and basis in (
        fact_metrics.FinancialPeriodBasis.ANNUAL,
        fact_metrics.FinancialPeriodBasis.POINT_IN_TIME,
    ):
        frequency = "annual"
    elif p in ("Q1", "Q2", "Q3", "Q4") and basis in (
        fact_metrics.FinancialPeriodBasis.DISCRETE_QUARTER,
        fact_metrics.FinancialPeriodBasis.POINT_IN_TIME,
    ):
        frequency = "quarterly"
    else:
        # A cumulative quarter or unknown duration is not interchangeable with a discrete quarter.
        raise ValueError("Unsupported fiscal period basis")
    assert basis is not None
    if item.duration_start is not None or item.duration_end is not None:
        if (
            item.duration_start is None
            or item.duration_end is None
            or item.duration_end.date() != item.fiscal_period_end.date()
        ):
            raise ValueError("Incomplete period duration")
        days = (item.duration_end.date() - item.duration_start.date()).days + 1
        if basis == fact_metrics.FinancialPeriodBasis.ANNUAL and not 350 <= days <= 380:
            raise ValueError("Incompatible annual duration")
        if (
            basis == fact_metrics.FinancialPeriodBasis.DISCRETE_QUARTER
            and not 75 <= days <= 105
        ):
            raise ValueError("Incompatible quarter duration")
    return _Period(
        f"{p} {item.fiscal_year}",
        item.fiscal_period_end.date(),
        item.symbol,
        basis,
        frequency,
    )


@dataclass(frozen=True)
class _Scalar:
    period: _Period
    unit: str
    currency: str | None
    value: int | float
    # Comparing a one-year and a three-year calculation under one formula is misleading.
    horizon: tuple[int, ...] = (0,)


def _calculated_value(item: results.CalculationResult) -> _Scalar:
    """Use the last saved input period and preserve the formula's comparison horizon."""
    if item.value is None or item.exclusion_reasons or not item.inputs:
        raise ValueError("Calculation lacks an eligible saved value")
    periods = {_period(source) for source in item.inputs}
    if len({(p.symbol, p.frequency, p.basis) for p in periods}) != 1:
        raise ValueError("Calculation has incompatible input periods")
    latest = max(periods, key=lambda p: p.end)

    # Fiscal offsets distinguish annual growth, quarter-to-quarter change and CAGR windows.
    def fiscal_index(period: _Period) -> int:
        """Index complete fiscal quarters independently of varying calendar year ends."""
        label, year = period.label.split()
        return int(year) * 4 + (int(label[1]) if label.startswith("Q") else 0)

    horizon = tuple(sorted(fiscal_index(latest) - fiscal_index(p) for p in periods))
    return _Scalar(latest, item.unit, item.currency, item.value, horizon)


@dataclass(frozen=True)
class _ComparisonBasis:
    """What every point in one chart must share to be plotted on the same axes."""

    symbol: str
    period_basis: fact_metrics.FinancialPeriodBasis
    frequency: str
    unit: str
    currency: str | None
    horizon: tuple[int, ...]
    display_unit: str

    @classmethod
    def of(cls, metric: str, scalar: _Scalar) -> "_ComparisonBasis":
        """Record a scalar's basis, keeping a currency only for monetary units."""
        monetary = scalar.unit in ("currency", "currency_per_share")
        if monetary and not scalar.currency:
            raise ValueError("Unknown currency")
        period = scalar.period
        return cls(
            symbol=period.symbol,
            period_basis=period.basis,
            frequency=period.frequency,
            unit=scalar.unit,
            currency=scalar.currency if monetary else None,
            horizon=scalar.horizon,
            display_unit=display_units.financial_display_unit(scalar.unit, metric),
        )


def _require_unique_references(spec: MemoChartSpec) -> None:
    if len(set(spec.metrics)) != len(spec.metrics) or len(
        set(spec.evidence_ids)
    ) != len(spec.evidence_ids):
        raise ValueError("Duplicate chart metric or evidence reference")


def _selected_scalars(
    spec: MemoChartSpec,
    snapshot: financial_analysis_sets.FinancialAnalysisSet,
    evidence_id: UUID,
) -> dict[str, _Scalar]:
    """Choose each selected metric's value from a saved fact or calculation."""
    _, item = snapshot.locate_observation(evidence_id)
    selected: dict[str, _Scalar] = {}
    if isinstance(item, drafts.FinancialFactDraft):
        for metric in spec.metrics:
            if metric in item.key_line_items:
                unit = item.metric_units.get(metric)
                if not unit:
                    raise ValueError("Unknown measure unit")
                selected[metric] = _Scalar(
                    _period(item), unit, item.currency, item.key_line_items[metric]
                )
    elif (
        isinstance(item, results.CalculationResult) and item.formula_id in spec.metrics
    ):
        selected[item.formula_id] = _calculated_value(item)
    if not selected:
        raise ValueError("Unsupported chart evidence or missing selected field")
    return selected


def _place_point(
    points: dict[date, MemoChartPoint], scalar: _Scalar, evidence_id: UUID
) -> None:
    period = scalar.period
    if period.end in points:
        raise ValueError("Ambiguous observation or inconsistent calculation horizon")
    points[period.end] = MemoChartPoint(
        period=period.label,
        period_end=period.end,
        value=scalar.value,
        evidence_id=evidence_id,
    )


def _single_basis(bases: set[_ComparisonBasis]) -> _ComparisonBasis:
    if len(bases) != 1:
        raise ValueError("Incompatible financial observations")
    (basis,) = bases
    return basis


def _chronological_series(
    points: dict[str, dict[date, MemoChartPoint]],
) -> tuple[MemoChartSeries, ...]:
    return tuple(
        MemoChartSeries(metric=metric, points=tuple(values[d] for d in sorted(values)))
        for metric, values in points.items()
    )


def _require_shared_grid(
    series: tuple[MemoChartSeries, ...], chart_type: ChartType
) -> None:
    """Require every series to share the same distinct, comparable periods."""
    grid = tuple((p.period, p.period_end) for p in series[0].points)
    if (
        not grid
        or len({label for label, _ in grid}) != len(grid)
        or any(
            tuple((p.period, p.period_end) for p in row.points) != grid
            for row in series
        )
        or (len(grid) < 2 and (chart_type == "line" or len(series) < 2))
    ):
        raise ValueError("A chart needs an unambiguous shared comparison period grid")


def _resolve_chart(
    spec: MemoChartSpec, snapshot: financial_analysis_sets.FinancialAnalysisSet
) -> ResolvedMemoChart:
    """Build a rectangular, chronological comparison without inferring missing values."""
    _require_unique_references(spec)
    points: dict[str, dict[date, MemoChartPoint]] = {
        metric: {} for metric in spec.metrics
    }
    bases: set[_ComparisonBasis] = set()
    for evidence_id in spec.evidence_ids:
        for metric, scalar in _selected_scalars(spec, snapshot, evidence_id).items():
            bases.add(_ComparisonBasis.of(metric, scalar))
            _place_point(points[metric], scalar, evidence_id)
    basis = _single_basis(bases)
    series = _chronological_series(points)
    _require_shared_grid(series, spec.type)
    return ResolvedMemoChart(
        id=spec.id,
        type=spec.type,
        caption=spec.caption,
        unit=basis.unit,
        currency=basis.currency,
        series=series,
    )


def _marker_lines(research_memo: str, lines: list[str]) -> dict[int, str | None]:
    """Index only literal, top-level Markdown paragraphs reserved for a chart."""
    markers: dict[int, str | None] = {}
    tokens = _MARKDOWN.parse(research_memo)
    for block, inline in zip(tokens, tokens[1:]):
        if block.type != "paragraph_open" or block.level or not block.map:
            continue
        start, end = block.map
        if end != start + 1 or inline.type != "inline" or not inline.children:
            continue
        source = lines[start].rstrip("\r\n")
        # The literal check protects code, escapes, links and reference definitions.
        if (
            len(inline.children) != 1
            or inline.children[0].type != "text"
            or inline.children[0].content != source
        ):
            continue
        if _MARKER_LIKE.fullmatch(source):
            match = _MARKER.fullmatch(source)
            markers[start] = match[1] if match else None
    return markers


def markdown_source_lines(research_memo: str) -> list[str]:
    """Use CommonMark line endings and preserve all original line terminators."""
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", research_memo)


def without_chart_markers(research_memo: str, omitted: set[str]) -> str:
    """Remove only the standalone paragraphs of charts omitted from publication."""
    lines = markdown_source_lines(research_memo)
    markers = _marker_lines(research_memo, lines)
    return "".join(
        line for i, line in enumerate(lines) if markers.get(i) not in omitted
    )


def resolve_memo_charts(
    research_memo: str,
    specs: tuple[MemoChartSpec, ...],
    financial_analysis: financial_analysis_sets.FinancialAnalysisSet,
) -> tuple[str, tuple[ResolvedMemoChart, ...]]:
    """Resolve each uniquely placed chart independently and remove unused chart tokens."""
    if "[[chart:" not in research_memo:
        return research_memo, ()
    lines = markdown_source_lines(research_memo)
    markers = _marker_lines(research_memo, lines)
    count = Counter(markers.values())
    spec_counts = Counter(spec.id for spec in specs)
    by_id = {spec.id: spec for spec in specs if spec_counts[spec.id] == 1}
    charts = []
    keep = set()
    for index, chart_id in markers.items():
        if chart_id is None or count[chart_id] != 1 or chart_id not in by_id:
            continue
        try:
            chart = _resolve_chart(by_id[chart_id], financial_analysis)
        except ValueError:
            continue
        charts.append(chart)
        keep.add(index)
    clean = "".join(
        line for i, line in enumerate(lines) if i not in markers or i in keep
    )
    return clean, tuple(charts)


def verify_resolved_charts(
    charts: tuple[ResolvedMemoChart, ...],
    financial_analysis: financial_analysis_sets.FinancialAnalysisSet,
    research_memo: str,
) -> None:
    """Raise ValueError if saved charts cannot be reproduced from their own evidence and markers."""
    specs = tuple(
        MemoChartSpec(
            id=chart.id,
            type=chart.type,
            caption=chart.caption,
            metrics=tuple(s.metric for s in chart.series),
            evidence_ids=chart.evidence_ids,
        )
        for chart in charts
    )
    clean, resolved = resolve_memo_charts(research_memo, specs, financial_analysis)
    if len(charts) > 8 or clean != research_memo or resolved != charts:
        raise ValueError(
            "Saved memo charts differ from their markers or selected financial evidence"
        )
