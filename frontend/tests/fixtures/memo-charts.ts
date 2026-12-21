import type { SavedMemo } from "../../src/api/research";
import { setId } from "./citations";

const observations = [
  {
    id: "afbad5ce-e62a-5ace-b530-1521a54b5948",
    year: 2025,
    end: "2025-09-27",
    net_income: 112010000000,
    free_cash_flow: 98767000000,
  },
  {
    id: "3c6431b9-23a7-5afe-90ae-59afe3363fdb",
    year: 2026,
    end: "2026-09-26",
    net_income: 132175000000,
    free_cash_flow: 136056000000,
  },
];

export function chartMemo(memo: SavedMemo) {
  const series = (["net_income", "free_cash_flow"] as const).map((metric) => ({
    metric,
    points: observations.map((row) => ({
      value: row[metric],
      period: `FY ${row.year}`,
      period_end: row.end,
      evidence_id: row.id,
    })),
  }));
  const chart = {
    id: "cash-vs-earnings",
    type: "line",
    caption: "Free cash flow overtook net income in FY 2026.",
    unit: "currency",
    currency: "USD",
    series,
  };
  memo.charts = [
    chart,
    {
      ...chart,
      id: "cash-in-2026",
      type: "grouped_bar",
      caption: "Cash generation and earnings in FY 2026.",
      series: series.map((s) => ({ ...s, points: s.points.slice(-1) })),
    },
  ];
  memo.cited_financial_evidence = observations.map((row) => ({
    id: row.id,
    set_id: setId,
    kind: "statement",
    observation: {
      kind: "cash_flow",
      symbol: "AAPL",
      fiscal_year: row.year,
      period: "FY",
      fiscal_period_end: row.end,
      currency: "USD",
      key_line_items: {
        net_income: row.net_income,
        free_cash_flow: row.free_cash_flow,
      },
      metric_units: { net_income: "currency", free_cash_flow: "currency" },
    },
  }));
  memo.research_memo =
    "# Saved company view\n\nOperating cash generation improved.\n\n[[chart:cash-vs-earnings]]\n\nThe closing year illustrates the change.\n\n[[chart:cash-in-2026]]";
  return chart;
}
