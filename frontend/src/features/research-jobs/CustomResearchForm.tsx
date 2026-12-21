import { useEffect, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { ApiError, errorMessage } from "../../api/client";
import { researchApi } from "../../api/research";
import type {
  FilingCounts,
  ResearchDefaults,
  ResearchQuestionInput,
} from "../../api/research";
import { Panel } from "../../components/Panel";
import { Arrow, Feedback } from "../../components/Primitives";
import { useSession } from "../auth/SessionProvider";
import { AcceptedResearchLink, PendingRecovery } from "./PendingRecovery";
import { useResearch } from "./ResearchProvider";
import { SubmissionFailure } from "./submissionFailure";
import styles from "./custom-research.module.css";

interface DraftQuestion extends ResearchQuestionInput {
  key: string;
}

/** Filing forms in display order, with the accessible name of each count. */
const forms = [
  ["10-K", "Annual reports"],
  ["10-Q", "Quarterly reports"],
  ["8-K", "Current events"],
] as const;

/** How a draft question differs from the loaded defaults. */
type QuestionChange = "edited" | "added" | undefined;

function changeOf(
  question: DraftQuestion,
  defaultText: Map<string, string>,
): QuestionChange {
  if (!question.default_question_id) return "added";
  return defaultText.get(question.default_question_id) === question.text
    ? undefined
    : "edited";
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/** "1 question edited · 2 added", naming only the changes that exist. */
function describeChanges(edited: number, added: number, removed: number) {
  const parts = (
    [
      [edited, "edited"],
      [added, "added"],
      [removed, "removed"],
    ] as const
  ).filter(([count]) => count > 0);
  return parts
    .map(([count, change], index) =>
      index === 0
        ? `${plural(count, "question")} ${change}`
        : `${count} ${change}`,
    )
    .join(" · ");
}

function allowanceNote(remaining: number): string {
  if (remaining === 0)
    return "Your research allowance is used. Contact your operator to request more.";
  if (remaining === 1)
    return "Uses your last remaining memo when the job is accepted.";
  return `Uses one of your ${remaining} remaining memos when the job is accepted.`;
}

/**
 * The custom research page body: heading, question editor and run panel.
 * Question metadata stays with the application; the draft holds only text,
 * stable default references and filing counts.
 */
export function CustomResearchForm({
  initialTicker,
  intro,
}: {
  initialTicker: string;
  /** Page heading and lede, shown beside **Reset to defaults**. */
  intro: ReactNode;
}) {
  const { expire } = useSession();
  const { allowance, pending, submitting, submit, submissionFailure } =
    useResearch();
  const [defaults, setDefaults] = useState<ResearchDefaults | null>(null);
  const [questions, setQuestions] = useState<DraftQuestion[]>([]);
  const [counts, setCounts] = useState<FilingCounts>({
    "10-K": 1,
    "10-Q": 1,
    "8-K": 1,
  });
  const [ticker, setTicker] = useState(initialTicker);
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const navigate = useNavigate();
  const applyDefaults = (value: ResearchDefaults) => {
    setQuestions(
      value.questions.map((question) => ({
        ...question,
        key: crypto.randomUUID(),
      })),
    );
    setCounts({ ...value.filing_counts });
  };
  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    setError(null);
    void researchApi
      .defaults(abort.signal)
      .then((value) => {
        if (abort.signal.aborted) return;
        setDefaults(value);
        applyDefaults(value);
        setStale(false);
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else setError(errorMessage(error));
      })
      .finally(() => {
        if (!abort.signal.aborted) setLoading(false);
      });
    return () => abort.abort();
  }, [revision, expire]);
  const baselineVersion = defaults?.baseline_version;
  const recovery = submissionFailure?.recovery;
  useEffect(() => {
    if (
      baselineVersion &&
      recovery?.kind === "reload_defaults" &&
      recovery.baselineVersion === baselineVersion
    )
      setStale(true);
  }, [baselineVersion, recovery]);
  const blocked =
    submitting || pending !== null || !allowance || allowance.remaining === 0;
  const textLimit = defaults
    ? Math.min(
        defaults.limits.max_question_characters,
        defaults.limits.max_query_characters,
      )
    : 0;
  const invalid =
    defaults &&
    (questions.length === 0 ||
      questions.length > defaults.limits.max_questions ||
      questions.some(
        (question) => !question.text.trim() || question.text.length > textLimit,
      ) ||
      Object.values(counts).some(
        (count) =>
          !Number.isSafeInteger(count) ||
          count < 1 ||
          count > defaults.limits.max_filings_per_form,
      ));
  const generate = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!defaults || invalid || blocked || stale) return;
    setError(null);
    const raw = JSON.stringify({
      baseline_version: defaults.baseline_version,
      questions: questions.map(({ default_question_id, text }) => ({
        ...(default_question_id ? { default_question_id } : {}),
        text,
      })),
      filing_counts: counts,
    });
    try {
      const accepted = await submit(
        { ticker: ticker.trim().toUpperCase(), customResearchJson: raw },
        "editor",
      );
      navigate(`/workspace/jobs/${accepted.research_job_id}`);
    } catch (error) {
      if (
        error instanceof SubmissionFailure &&
        (error.kind === "local" || error.kind === "rejected")
      ) {
        setError(error.message);
        if (error.recovery?.kind === "reload_defaults") setStale(true);
      }
    }
  };
  const reset = (
    <button
      type="button"
      className={`button button--secondary ${styles.reset}`}
      disabled={!defaults || blocked}
      onClick={() => {
        if (!defaults) return;
        applyDefaults(defaults);
        setError(null);
      }}
    >
      Reset to defaults
    </button>
  );
  const header = (
    <div className={styles.header}>
      <div className={styles.intro}>{intro}</div>
      {reset}
    </div>
  );
  if (loading)
    return (
      <>
        {header}
        <p role="status" className={styles.loading}>
          Loading current questions and limits…
        </p>
      </>
    );
  if (!defaults)
    return (
      <>
        {header}
        <Feedback kind="error">
          {error ?? "Defaults unavailable."}{" "}
          <button
            className="inline-button"
            onClick={() => setRevision((value) => value + 1)}
          >
            Retry defaults
          </button>
        </Feedback>
      </>
    );
  const defaultText = new Map(
    defaults.questions.flatMap((question) =>
      question.default_question_id
        ? [[question.default_question_id, question.text] as const]
        : [],
    ),
  );
  const changes = questions.map((question) => changeOf(question, defaultText));
  const edited = changes.filter((change) => change === "edited").length;
  const added = changes.filter((change) => change === "added").length;
  const removed = defaults.questions.filter(
    (question) =>
      question.default_question_id &&
      !questions.some(
        (item) => item.default_question_id === question.default_question_id,
      ),
  ).length;
  const maxFilings = defaults.limits.max_filings_per_form;
  const setCount = (form: keyof FilingCounts, count: number) =>
    setCounts((value) => ({ ...value, [form]: count }));
  return (
    <>
      {header}
      <form
        className={styles.layout}
        onSubmit={(event) => void generate(event)}
        aria-label="Custom research"
      >
        <div className={styles.editor}>
          {error && <Feedback kind="error">{error}</Feedback>}
          {stale && (
            <div className={styles.stale}>
              <button
                type="button"
                className="button button--secondary"
                disabled={blocked}
                onClick={() => setRevision((value) => value + 1)}
              >
                Reload current defaults
              </button>
              <p>
                Reloading replaces this draft. Review it before submitting
                again.
              </p>
            </div>
          )}
          <fieldset
            disabled={blocked || stale}
            className={styles.fields}
            aria-labelledby="custom-questions-heading"
          >
            <div className={styles.listHeading}>
              <h2 id="custom-questions-heading">Questions to follow</h2>
              <p>
                <strong>{questions.length}</strong> of{" "}
                {defaults.limits.max_questions}
              </p>
            </div>
            <ol className={styles.questions}>
              {questions.map((question, index) => {
                const change = changes[index];
                return (
                  <li key={question.key} data-change={change}>
                    <label
                      className={styles.number}
                      htmlFor={`question-${question.key}`}
                    >
                      <span className="sr-only">Question </span>
                      {index + 1}
                    </label>
                    <textarea
                      id={`question-${question.key}`}
                      value={question.text}
                      required
                      maxLength={textLimit}
                      rows={1}
                      onChange={(event) =>
                        setQuestions((items) =>
                          items.map((item) =>
                            item.key === question.key
                              ? { ...item, text: event.target.value }
                              : item,
                          ),
                        )
                      }
                    />
                    <div className={styles.rowActions}>
                      {change && (
                        <span className={styles.change}>
                          {change === "edited" ? "Edited" : "New"}
                        </span>
                      )}
                      <button
                        type="button"
                        className={styles.remove}
                        aria-label={`Remove question ${index + 1}`}
                        disabled={questions.length === 1}
                        onClick={() =>
                          setQuestions((items) =>
                            items.filter((item) => item.key !== question.key),
                          )
                        }
                      >
                        Remove
                      </button>
                    </div>
                  </li>
                );
              })}
            </ol>
            <button
              type="button"
              className={`button button--secondary ${styles.add}`}
              disabled={questions.length >= defaults.limits.max_questions}
              onClick={() =>
                setQuestions((items) => [
                  ...items,
                  { key: crypto.randomUUID(), text: "" },
                ])
              }
            >
              <span aria-hidden="true">+</span>Add question
            </button>
            <p className={styles.help}>
              Keep up to {defaults.limits.max_questions} questions of at most{" "}
              {textLimit.toLocaleString("en-US")} characters each.
            </p>
          </fieldset>
        </div>
        <div className={styles.aside}>
          <Panel className={styles.run}>
            <h2 className={styles.runHeading}>Run this research</h2>
            <PendingRecovery />
            {submissionFailure && (
              <Feedback kind="error">{submissionFailure.message}</Feedback>
            )}
            <label className={styles.label} htmlFor="custom-ticker">
              Company ticker
            </label>
            <input
              id="custom-ticker"
              className={styles.ticker}
              value={ticker}
              onChange={(event) => setTicker(event.target.value)}
              autoComplete="off"
              placeholder="e.g. NVDA"
              required
              pattern="[A-Za-z0-9]{1,10}"
              maxLength={10}
              disabled={blocked || stale}
            />
            <fieldset className={styles.counts} disabled={blocked || stale}>
              <legend className={styles.label}>Filings to search</legend>
              {forms.map(([form, label]) => {
                const count = counts[form];
                const known = Number.isSafeInteger(count);
                return (
                  <div key={form} className={styles.count}>
                    <span>Form {form}</span>
                    <div className={styles.stepper}>
                      <button
                        type="button"
                        aria-label={`Fewer ${label.toLowerCase()}`}
                        disabled={known && count <= 1}
                        onClick={() =>
                          setCount(form, known ? Math.max(1, count - 1) : 1)
                        }
                      >
                        −
                      </button>
                      <input
                        type="number"
                        aria-label={`${label} count`}
                        min={1}
                        max={maxFilings}
                        required
                        value={known ? count : ""}
                        onChange={(event) =>
                          setCount(form, event.target.valueAsNumber)
                        }
                      />
                      <button
                        type="button"
                        aria-label={`More ${label.toLowerCase()}`}
                        disabled={known && count >= maxFilings}
                        onClick={() =>
                          setCount(
                            form,
                            known ? Math.min(maxFilings, count + 1) : 1,
                          )
                        }
                      >
                        +
                      </button>
                    </div>
                  </div>
                );
              })}
              <p className={styles.help}>
                One to {maxFilings} of each form. The latest available filings
                are searched; fewer may exist, and every year is not guaranteed.
              </p>
            </fieldset>
            {invalid && (
              <Feedback kind="error">
                Keep one to {defaults.limits.max_questions} nonempty questions
                within the text limit, and filing counts within the displayed
                bounds.
              </Feedback>
            )}
            <button
              className={`button button--primary ${styles.generate}`}
              type="submit"
              disabled={blocked || Boolean(invalid) || stale}
            >
              {submitting ? "Submitting…" : "Generate custom memo"}
              <Arrow />
            </button>
            {allowance && (
              <p className={styles.help}>
                {allowanceNote(allowance.remaining)}
              </p>
            )}
            <AcceptedResearchLink />
          </Panel>
          {(edited > 0 || added > 0 || removed > 0) && (
            <Panel className={styles.summary}>
              <p className={styles.summaryHeading}>
                {describeChanges(edited, added, removed)}
              </p>
              <p>
                Edited and new questions are searched with your wording across
                all selected filings. Unchanged questions keep their curated
                searches.
              </p>
            </Panel>
          )}
        </div>
      </form>
    </>
  );
}
