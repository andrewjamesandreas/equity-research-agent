import type { ReactNode } from "react";
import type { FinancialEvidence, PassageEvidence } from "../../api/evidence";
import { savedValue } from "../../api/evidence";
import type { MemoClaim } from "./citation-lineage";
import {
  date,
  financialObservations,
  financialTitle,
  fiscalPeriod,
} from "./financial-display";
import styles from "./evidence-panel.module.css";

interface Step {
  title: string;
  body: ReactNode;
  meta?: string;
}

function joined(values: unknown[]): string {
  return values
    .filter(
      (value): value is string | number =>
        (typeof value === "string" && value.trim() !== "") ||
        (typeof value === "number" && Number.isFinite(value)),
    )
    .join(" · ");
}

function claimStep(claim: MemoClaim | undefined): Step[] {
  return claim
    ? [
        {
          title: "Claim in memo",
          body: claim.text,
          meta: claim.location,
        },
      ]
    : [];
}

/** Claim, then the cited passage or table. SEC passages have no calculation. */
export function passageSteps(
  evidence: PassageEvidence,
  claim: MemoClaim | undefined,
  table: boolean,
): Step[] {
  const { source } = evidence;
  return [
    ...claimStep(claim),
    {
      title: table ? "Source table" : "Source passage",
      body: `“${evidence.excerpt.trim()}”`,
      meta: joined([
        typeof source.form_type === "string" && `Form ${source.form_type}`,
        typeof source.reporting_period === "string" &&
          `period ${source.reporting_period}`,
        source.section_heading ?? source.section_path,
      ]),
    },
  ];
}

const sourceTitles: Record<FinancialEvidence["evidenceKind"], string> = {
  statement: "Source statement",
  ttm: "Source measures",
  quote: "Source quote",
  calculation: "Source inputs",
  peer_metric: "Peer inputs",
};

/** Claim, the saved inputs, and the calculation when one was saved. */
export function financialSteps(
  evidence: FinancialEvidence,
  claim: MemoClaim | undefined,
): Step[] {
  const item = evidence.observation;
  const rows = financialObservations(evidence);
  const labels = [...new Set(rows.map((row) => row.label))];
  const periods = [
    ...new Set(
      rows
        .map(
          ({ context }) =>
            fiscalPeriod(context) ||
            date(context.fiscal_period_end ?? context.reporting_period_end),
        )
        .filter(Boolean),
    ),
  ];
  const steps = [
    ...claimStep(claim),
    {
      title: sourceTitles[evidence.evidenceKind],
      body: labels.length
        ? labels.join(", ")
        : "Saved observations unavailable.",
      meta: joined([
        rows[0]?.source.provider ?? item.provider,
        item.symbol,
        periods.join(", "),
      ]),
    },
  ];
  if (evidence.evidenceKind === "calculation")
    steps.push({
      title: "Calculation",
      body: `${financialTitle(evidence)} from ${rows.length} saved ${rows.length === 1 ? "input" : "inputs"}.`,
      meta: joined([
        typeof item.formula_id === "string" &&
          `Saved formula ${item.formula_id}`,
      ]),
    });
  if (evidence.evidenceKind === "peer_metric")
    steps.push({
      title: "Calculation",
      body:
        typeof item.valid_count === "number"
          ? `Median of ${savedValue(item.valid_count)} eligible peers.`
          : "Median of the eligible peers.",
      meta: joined([financialTitle(evidence)]),
    });
  return steps;
}

/** Lineage from the memo claim to its saved evidence, one row per step. */
export function LineageSteps({ steps }: { steps: Step[] }) {
  return (
    <div className={styles.steps} aria-label="Citation lineage" role="group">
      {steps.map((step, index) => (
        <div
          className={styles.step}
          key={step.title}
          data-first={index === 0 || undefined}
        >
          <span className={styles.marker} aria-hidden="true" />
          <div>
            <p className={styles.stepTitle}>{step.title}</p>
            <p className={styles.stepBody}>{step.body}</p>
            {step.meta && <p className={styles.stepMeta}>{step.meta}</p>}
          </div>
        </div>
      ))}
    </div>
  );
}
