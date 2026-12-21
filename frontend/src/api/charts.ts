import {
  citationKey,
  record,
  type CitationIndex,
  type FinancialEvidence,
} from "./evidence";
import { resolveDisplayUnit } from "./financial-units";

interface ChartPoint {
  period: string;
  period_end: string;
  value: number;
  evidence: FinancialEvidence;
}

export interface MemoChart {
  id: string;
  type: "line" | "grouped_bar";
  caption: string;
  displayUnit: string;
  currency: string | null;
  series: { metric: string; points: ChartPoint[] }[];
}

export const chartId = /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;
const nonblank = (value: unknown): value is string =>
  typeof value === "string" && value.trim().length > 0;

function isCalendarDate(value: unknown): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value))
    return false;
  const day = new Date(value);
  return Number.isFinite(day.getTime()) && day.toISOString().startsWith(value);
}

function parseChart(
  item: Record<string, unknown>,
  index: CitationIndex,
): MemoChart | undefined {
  if (
    !nonblank(item.id) ||
    !chartId.test(item.id) ||
    item.id.length > 64 ||
    (item.type !== "line" && item.type !== "grouped_bar") ||
    !nonblank(item.caption) ||
    item.caption.length > 1000 ||
    /\[\[|\]\]/.test(item.caption) ||
    !nonblank(item.unit) ||
    (item.currency != null && !nonblank(item.currency)) ||
    (["currency", "currency_per_share"].includes(item.unit) &&
      !item.currency) ||
    !Array.isArray(item.series) ||
    !item.series.length ||
    item.series.length > 8
  )
    return;
  const series: MemoChart["series"] = [];
  for (const entry of item.series) {
    if (
      !record(entry) ||
      !nonblank(entry.metric) ||
      series.some((series) => series.metric === entry.metric) ||
      !Array.isArray(entry.points) ||
      entry.points.length <
        (item.type === "line" || item.series.length === 1 ? 2 : 1) ||
      entry.points.length > 64
    )
      return;
    const points: ChartPoint[] = [];
    for (const point of entry.points) {
      if (
        !record(point) ||
        !nonblank(point.period) ||
        !isCalendarDate(point.period_end) ||
        typeof point.value !== "number" ||
        !Number.isFinite(point.value) ||
        typeof point.evidence_id !== "string"
      )
        return;
      const evidence = index.get(citationKey("financial", point.evidence_id));
      if (
        evidence?.kind !== "financial" ||
        (evidence.evidenceKind !== "statement" &&
          evidence.evidenceKind !== "calculation")
      )
        return;
      const previous = points.at(-1);
      if (
        (previous && previous.period_end >= point.period_end) ||
        points.some((existing) => existing.period === point.period)
      )
        return;
      const expected = series[0]?.points[points.length];
      if (
        expected &&
        (point.period !== expected.period ||
          point.period_end !== expected.period_end)
      )
        return;
      points.push({
        period: point.period,
        period_end: point.period_end,
        value: point.value,
        evidence,
      });
    }
    if (series.length && points.length !== series[0].points.length) return;
    series.push({ metric: entry.metric, points });
  }
  return {
    id: item.id,
    type: item.type,
    caption: item.caption,
    displayUnit: resolveDisplayUnit(
      item.display_unit,
      item.unit,
      series[0].metric,
    ),
    currency: item.currency ?? null,
    series,
  };
}

// Chart payloads are optional. Only expose unambiguous definitions linked to this memo's financial evidence.
export function memoCharts(
  raw: unknown,
  evidence: CitationIndex,
): ReadonlyMap<string, MemoChart> {
  const charts = new Map<string, MemoChart>();
  if (!Array.isArray(raw)) return charts;
  const seen = new Set<string>();
  for (const item of raw) {
    if (!record(item) || typeof item.id !== "string") continue;
    if (seen.has(item.id)) {
      charts.delete(item.id);
      continue;
    }
    seen.add(item.id);
    if (charts.size < 8) {
      const chart = parseChart(item, evidence);
      if (chart) charts.set(chart.id, chart);
    }
  }
  return charts;
}
