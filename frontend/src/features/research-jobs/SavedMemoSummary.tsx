import type { ReactNode } from "react";
import type { MemoChart } from "../../api/charts";
import type { CitationIndex } from "../../api/evidence";
import type { SavedQuestion } from "../../api/research";
import { Panel } from "../../components/Panel";
import { categoryLabel } from "../../components/question-coverage";
import styles from "./saved-memo.module.css";

/** Questions without a full answer, in saved order. */
const openQuestions = (questions: readonly SavedQuestion[]) =>
  questions.filter((question) => question.status !== "answered");

const gapWording: Record<
  Exclude<SavedQuestion["status"], "answered">,
  string
> = {
  partial: "partial",
  insufficient_evidence: "insufficient",
  conflicting_evidence: "conflicting",
};

function list(items: string[]) {
  return items.length < 2
    ? items.join("")
    : `${items.slice(0, -1).join(", ")} or ${items[items.length - 1]}`;
}

/**
 * Counts of the evidence a saved memo cites: SEC passages and financial
 * figures that resolve in its saved response, and its saved charts. Kinds
 * with nothing saved are left out.
 */
export function citedCounts(
  index: CitationIndex,
  charts: ReadonlyMap<string, MemoChart>,
) {
  let passages = 0;
  let figures = 0;
  for (const evidence of index.values())
    if (evidence.kind === "passage") passages++;
    else figures++;
  const rows = [
    ["SEC passages", passages],
    ["Financial figures", figures],
    ["Charts", charts.size],
  ] as const;
  return rows.filter(([, count]) => count > 0);
}

/** The non-empty {@link citedCounts} rows, or nothing when all are empty. */
export function CitedCounts({
  rows,
}: {
  rows: ReturnType<typeof citedCounts>;
}) {
  if (!rows.length) return null;
  return (
    <Panel label="Cited in this memo">
      <dl className={styles.counts}>
        {rows.map(([label, count]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{count}</dd>
          </div>
        ))}
      </dl>
    </Panel>
  );
}

/**
 * The saved questions without a full answer and the category holding most
 * of them, linking to the Questions tab.
 */
export function GapsToWatch({
  questions,
  notice,
}: {
  /** Saved assessments in saved order, once loaded. */
  questions?: readonly SavedQuestion[];
  /** Shown while questions load or after a failure. */
  notice: ReactNode;
}) {
  if (!questions) return <Panel label="Gaps to watch">{notice}</Panel>;
  if (!questions.length) return null;
  const open = openQuestions(questions);
  if (!open.length)
    return (
      <Panel label="Gaps to watch">
        <p className={styles.note}>
          All {questions.length} questions are answered in full.
        </p>
      </Panel>
    );
  const kinds = [...new Set(open.map((question) => question.status))];
  const byCategory = new Map<string, number>();
  for (const question of open)
    byCategory.set(
      question.category,
      (byCategory.get(question.category) ?? 0) + 1,
    );
  const [category, largest] = [...byCategory].reduce((top, entry) =>
    entry[1] > top[1] ? entry : top,
  );
  const wording = list(
    kinds.map((kind) => gapWording[kind as keyof typeof gapWording]),
  );
  return (
    <Panel label="Gaps to watch">
      <p className={styles.note}>
        {open.length === 1
          ? `1 question is ${wording}.`
          : `${open.length} questions are ${wording}.`}{" "}
        {open.length > 1 &&
          (byCategory.size > 1
            ? `The largest gaps are in ${categoryLabel(category).toLowerCase()} (${largest}).`
            : `All are in ${categoryLabel(category).toLowerCase()}.`)}
      </p>
      <a className={styles.link} href="#questions">
        See open questions <span aria-hidden="true">→</span>
      </a>
    </Panel>
  );
}
