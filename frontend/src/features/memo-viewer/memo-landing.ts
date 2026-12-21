import { fromMarkdown } from "mdast-util-from-markdown";
import { toString } from "mdast-util-to-string";
import type { MemoChart } from "../../api/charts";
import {
  evidenceDisplayUnit,
  record,
  type CitationIndex,
  type FinancialEvidence,
} from "../../api/evidence";
import type { KeyFigure } from "../../components/KeyFigures";
import { formattedValue } from "./financial-display";

/** A filing named in the memo's source list. */
export interface MemoFiling {
  form: string;
  url: string;
  period?: string;
  date?: string;
}

/**
 * The memo's central question, when the saved Markdown states one as a bold
 * "The central question: …" lead-in. Memos without one have no lede.
 */
export function centralQuestion(markdown: string): string | undefined {
  for (const node of fromMarkdown(markdown).children) {
    if (node.type !== "paragraph") continue;
    const lead = node.children[0];
    if (lead?.type !== "strong") continue;
    const match = toString(lead).match(
      /^(?:the\s+)?central question:\s*(.+)$/i,
    );
    if (match) return match[1].trim();
  }
  return undefined;
}

const fiscalYear = (evidence: FinancialEvidence) =>
  typeof evidence.observation.fiscal_year === "number"
    ? evidence.observation.fiscal_year
    : undefined;

function annualStatements(index: CitationIndex, kind: string) {
  const rows: FinancialEvidence[] = [];
  for (const evidence of index.values())
    if (
      evidence.kind === "financial" &&
      evidence.evidenceKind === "statement" &&
      evidence.observation.kind === kind &&
      evidence.observation.period === "FY" &&
      fiscalYear(evidence) !== undefined
    )
      rows.push(evidence);
  return rows.sort((a, b) => fiscalYear(b)! - fiscalYear(a)!);
}

function lineItem(evidence: FinancialEvidence | undefined, metric: string) {
  const items = evidence?.observation.key_line_items;
  const value = record(items) ? items[metric] : undefined;
  return typeof value === "number" && Number.isFinite(value)
    ? value
    : undefined;
}

function calculation(index: CitationIndex, formula: string) {
  for (const evidence of index.values())
    if (
      evidence.kind === "financial" &&
      evidence.evidenceKind === "calculation" &&
      evidence.observation.formula_id === formula &&
      typeof evidence.observation.value === "number" &&
      Number.isFinite(evidence.observation.value)
    )
      return evidence;
  return undefined;
}

export const currencySymbols: Record<string, string> = {
  USD: "$",
  EUR: "€",
  GBP: "£",
};
const oneDecimal = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});
const twoDecimals = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/** Scale of a set of currency amounts: billions, millions or units. */
export function moneyScale(values: number[]) {
  const largest = Math.max(0, ...values.map(Math.abs));
  return largest >= 1e9
    ? { divisor: 1e9, suffix: "bn" }
    : largest >= 1e6
      ? { divisor: 1e6, suffix: "m" }
      : { divisor: 1, suffix: "" };
}

function money(value: number, currency: unknown) {
  const code = typeof currency === "string" ? currency : "";
  const { divisor, suffix } = moneyScale([value]);
  const amount = (divisor === 1 ? twoDecimals : oneDecimal).format(
    value / divisor,
  );
  const symbol = currencySymbols[code];
  return symbol
    ? `${value < 0 ? "−" : ""}${symbol}${amount.replace("-", "")}${suffix}`
    : [code, amount + suffix].filter(Boolean).join(" ");
}

const signed = (text: string, value: number) =>
  value > 0 ? `+${text}` : value < 0 ? `−${text.replace("-", "")}` : text;

/** A saved calculation's value as a signed change, such as "+20.3%". */
function change(evidence: FinancialEvidence) {
  const value = evidence.observation.value as number;
  const unit = evidenceDisplayUnit(
    evidence,
    evidence.observation.unit,
    evidence.observation.formula_id,
  );
  if (unit === "percent")
    return signed(`${oneDecimal.format(value * 100)}%`, value);
  if (unit === "percentage_points")
    return signed(`${oneDecimal.format(value)} pts`, value);
  return formattedValue(value, unit, evidence.observation.currency);
}

/**
 * Headline figures read from the memo's saved financial evidence: the latest
 * annual revenue and operating cash flow, and saved calculations of margin
 * change and diluted earnings per share. Changes appear only when a saved
 * calculation or statement supplies them; nothing here is derived.
 */
export function memoKeyFigures(index: CitationIndex): KeyFigure[] {
  const figures: KeyFigure[] = [];
  const [income] = annualStatements(index, "income_statement");
  const revenue = lineItem(income, "revenue");
  if (income && revenue !== undefined) {
    const growth = calculation(index, "revenue.growth.v1");
    figures.push({
      label: `Revenue, FY ${fiscalYear(income)}`,
      value: money(revenue, income.observation.currency),
      change: growth && change(growth),
      detail: growth && "year on year",
    });
  }
  const margin = calculation(index, "operating_income.margin_change.v1");
  if (margin)
    figures.push({
      label: "Operating margin",
      value: change(margin),
      detail: "change on the prior year",
    });
  const [cash, priorCash] = annualStatements(index, "cash_flow");
  const operating = lineItem(cash, "operating_cash_flow");
  if (cash && operating !== undefined) {
    const prior = lineItem(priorCash, "operating_cash_flow");
    figures.push({
      label: `Operating cash flow, FY ${fiscalYear(cash)}`,
      value: money(operating, cash.observation.currency),
      detail:
        prior !== undefined
          ? `from ${money(prior, priorCash!.observation.currency)} in FY ${fiscalYear(priorCash!)}`
          : undefined,
    });
  }
  const eps = calculation(index, "net_income.per_diluted_share.v1");
  if (eps) {
    const growth = calculation(index, "net_income.per_diluted_share.growth.v1");
    figures.push({
      label: "Diluted earnings per share",
      value: money(eps.observation.value as number, eps.observation.currency),
      change: growth && change(growth),
      detail: growth && "year on year",
    });
  }
  return figures;
}

/** The first saved chart with at least two periods, for the hero. */
export function heroChart(charts: ReadonlyMap<string, MemoChart>) {
  for (const chart of charts.values())
    if (chart.series[0].points.length >= 2) return chart;
  return undefined;
}
