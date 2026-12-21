import type { ReactNode } from "react";
import type { MemoChart } from "../../api/charts";
import type { SavedQuestion } from "../../api/research";
import { HeroBand } from "../../components/HeroBand";
import { Panel } from "../../components/Panel";
import { Arrow } from "../../components/Primitives";
import { QuestionTracker } from "../../components/QuestionTracker";
import type { SectionNames } from "./memo-outline";
import { formattedValue, label } from "./financial-display";
import { currencySymbols, moneyScale, type MemoFiling } from "./memo-landing";
import styles from "./memo-landing.module.css";

/**
 * Opening band of a memo page: headline, central question, filing periods,
 * the two reading actions, and the lead saved chart on the right. Phones show
 * the headline, central question and one full-width reading action.
 */
export function MemoHero({
  kicker,
  headline,
  lede,
  filings,
  questionCount,
  chart,
  meta,
  actions,
}: {
  kicker: ReactNode;
  headline: string;
  lede?: string;
  filings: readonly MemoFiling[];
  /** Saved assessments, once loaded. */
  questionCount?: number;
  chart?: MemoChart;
  /** Replaces the filing periods and question count, such as on a saved job. */
  meta?: ReactNode;
  /** Replaces the two reading actions. */
  actions?: ReactNode;
}) {
  const facts = [
    ...filings
      .filter((filing) => filing.period)
      .map((filing) => `${filing.form} period ended ${filing.period}`),
    questionCount !== undefined && `${questionCount} research questions`,
  ].filter(Boolean);
  return (
    <HeroBand
      kicker={kicker}
      title={/[.?!]$/.test(headline) ? headline : `${headline}.`}
      lede={lede}
      meta={meta ?? (facts.length ? facts.join(" · ") : undefined)}
      actions={
        actions ?? (
          <>
            <a
              className={`button button--primary ${styles.read}`}
              href="#memo/overview"
            >
              Read the memo
              <Arrow />
            </a>
            <a
              className={`button button--secondary ${styles.wideOnly}`}
              href="#questions"
            >
              {questionCount !== undefined
                ? `See the ${questionCount} questions`
                : "See the questions"}
            </a>
          </>
        )
      }
      aside={chart && <HeroChart chart={chart} />}
      asideAlign="end"
      // Phones go from the hero to the key figures and tabs. The default
      // facts repeat the outline and tab count; a saved job's meta stays.
      narrowHides={meta ? ["aside"] : ["meta", "aside"]}
    />
  );
}

const amount = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

/**
 * One bar per series comparing the chart's last two saved periods: an
 * outline for the earlier period and a fill for the latest.
 */
function HeroChart({ chart }: { chart: MemoChart }) {
  const periods = chart.series[0].points;
  const latest = periods.length - 1;
  const [before, after] = [periods[latest - 1].period, periods[latest].period];
  const rows = chart.series.map((series) => ({
    metric: series.metric,
    previous: series.points[latest - 1].value,
    current: series.points[latest].value,
  }));
  const values = rows.flatMap((row) => [row.previous, row.current]);
  const largest = Math.max(...values.map(Math.abs)) || 1;
  const currency = chart.displayUnit === "currency" && chart.currency;
  const scale = currency ? moneyScale(values) : undefined;
  const format = (value: number) =>
    scale
      ? amount.format(value / scale.divisor)
      : formattedValue(value, chart.displayUnit, chart.currency);
  const unit = currency
    ? `${currencySymbols[currency] ?? currency + " "}${scale!.suffix}`
    : undefined;
  const width = (value: number) => `${(Math.abs(value) / largest) * 100}%`;
  return (
    <figure className={styles.chart}>
      <div className={styles.chartHead}>
        <span>{unit ? `${unit}, last two periods` : "Last two periods"}</span>
        <span>
          Outline {before}, fill {after}
        </span>
      </div>
      <ul className={styles.bars}>
        {rows.map((row, index) => (
          <li
            key={row.metric}
            aria-label={`${label(row.metric)}: ${format(row.current)} in ${after}, ${format(row.previous)} in ${before}${unit ? `, ${unit}` : ""}`}
          >
            <span className={styles.barLabel} aria-hidden="true">
              {label(row.metric)}
            </span>
            <span className={styles.track} aria-hidden="true">
              <i
                className={styles.previous}
                style={{ width: width(row.previous) }}
              />
              <i
                className={styles.current}
                data-lead={index === 0 ? "" : undefined}
                style={{ width: width(row.current) }}
              />
            </span>
            <span className={styles.barValue} aria-hidden="true">
              {format(row.current)}
            </span>
          </li>
        ))}
      </ul>
      <figcaption className={styles.caption}>{chart.caption}</figcaption>
    </figure>
  );
}

/** The memo outline and its source filings, for the left rail. */
export function MemoRail({
  links,
  current,
  filings,
  sourceLabel,
}: {
  links: SectionNames;
  /** Section ID marked as the current location. */
  current: string;
  filings: readonly MemoFiling[];
  /** Issuer name used in each filing link's accessible name. */
  sourceLabel: string;
}) {
  return (
    <aside className="desk-rail" aria-label="Report navigation">
      <nav aria-label="In this memo">
        <p className="desk-kicker">In this memo</p>
        {links.map(([key, text]) => (
          <a
            key={key}
            href={`#memo/${encodeURIComponent(key)}`}
            aria-current={key === current ? "location" : undefined}
          >
            {text}
          </a>
        ))}
      </nav>
      {filings.length > 0 && (
        <div className="desk-sources">
          <p className="desk-kicker">Source filings</p>
          {filings.map((f) => (
            <a
              key={f.url}
              href={f.url}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={`${sourceLabel} Form ${f.form}${f.date ? ", period ended " + f.date : ""}`}
            >
              <strong>Form {f.form}</strong>
              {f.period && <span>Period ended {f.period}</span>}
            </a>
          ))}
        </div>
      )}
    </aside>
  );
}

/**
 * Right-hand column of a memo page: saved question coverage as a compact
 * tracker linking to the Questions tab, and how the memo was checked.
 * `children` replaces those panels, such as a saved job's citation counts.
 */
export function CoverageColumn({
  questions,
  notice,
  label = "Question coverage summary",
  children,
}: {
  /** Saved assessments in saved order, once loaded. */
  questions?: readonly SavedQuestion[];
  /** Shown in place of the tracker while questions load or after a failure. */
  notice?: ReactNode;
  /** The column's accessible name. */
  label?: string;
  children?: ReactNode;
}) {
  return (
    <aside className={styles.coverage} aria-label={label}>
      {children ?? <DefaultCoverage questions={questions} notice={notice} />}
    </aside>
  );
}

function DefaultCoverage({
  questions,
  notice,
}: {
  questions?: readonly SavedQuestion[];
  notice?: ReactNode;
}) {
  return (
    <>
      <Panel label="Question coverage">
        {questions ? (
          <>
            <QuestionTracker questions={questions} size="compact" />
            <a className={styles.trackerLink} href="#questions">
              Open the question tracker
            </a>
          </>
        ) : (
          notice
        )}
      </Panel>
      <Panel label="How it was checked">
        <p className={styles.note}>
          Each quote is matched to the stored filing text, and the financial
          maths is computed in code, not by the model.
        </p>
      </Panel>
    </>
  );
}
