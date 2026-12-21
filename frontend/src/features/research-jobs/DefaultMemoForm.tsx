import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { researchApi } from "../../api/research";
import type { FilingCounts, ResearchDefaults } from "../../api/research";
import { Panel } from "../../components/Panel";
import { Arrow, Feedback } from "../../components/Primitives";
import { AcceptedResearchLink, PendingRecovery } from "./PendingRecovery";
import { useResearch } from "./ResearchProvider";
import styles from "./default-memo-form.module.css";

/** The custom research editor's page. */
const customResearchPath = "/workspace/custom";

function joinForms(forms: string[]): string {
  return forms.length > 1
    ? `${forms.slice(0, -1).join(", ")} and ${forms[forms.length - 1]}`
    : forms.join("");
}

/** "104 default questions · 10-K, 10-Q and 8-K" from the loaded defaults. */
function describeDefaults(defaults: ResearchDefaults): string {
  const count = defaults.questions.length;
  const forms = (
    Object.keys(defaults.filing_counts) as (keyof FilingCounts)[]
  ).filter((form) => defaults.filing_counts[form] > 0);
  const questions = `${count} default ${count === 1 ? "question" : "questions"}`;
  return forms.length ? `${questions} · ${joinForms(forms)}` : questions;
}

/** Reads the default Question Set for the card's footnote; hidden on failure. */
function useDefaultsSummary(): string | null {
  const [summary, setSummary] = useState<string | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    researchApi
      .defaults(abort.signal)
      .then((value) => {
        if (!abort.signal.aborted) setSummary(describeDefaults(value));
      })
      .catch(() => {
        /* The footnote is optional; the custom editor reports read failures. */
      });
    return () => abort.abort();
  }, []);
  return summary;
}

/** The workspace hero's new-memo card: ticker, allowance and recovery. */
export function DefaultMemoForm() {
  const {
    allowance,
    allowanceError,
    pending,
    submitting,
    submissionFailure,
    refresh,
    submit,
  } = useResearch();
  const [ticker, setTicker] = useState("");
  const navigate = useNavigate();
  const defaults = useDefaultsSummary();
  const generate = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    try {
      const result = await submit({ ticker: ticker.trim().toUpperCase() });
      navigate(`/workspace/jobs/${result.research_job_id}`);
    } catch {
      /* Submission feedback is owned by the provider. */
    }
  };
  const closed = submitting || !allowance || allowance.remaining === 0;
  return (
    <Panel className={styles.card}>
      <div className={styles.heading}>
        <h2 id="generate-heading">New research memo</h2>
        <p className={styles.allowance} role="status">
          {allowance ? (
            <>
              <strong>{allowance.remaining}</strong> of {allowance.run_limit}{" "}
              memos left
            </>
          ) : allowanceError ? (
            "Allowance unavailable"
          ) : (
            "Checking allowance…"
          )}
        </p>
      </div>
      {allowanceError && (
        <Feedback kind="error">
          {allowanceError}{" "}
          <button className="inline-button" onClick={() => void refresh()}>
            Retry allowance check
          </button>
        </Feedback>
      )}
      {allowance?.remaining === 0 && (
        <p className={styles.note}>
          Your research allowance is used. Contact your operator to request
          more.
        </p>
      )}
      {submissionFailure && (
        <Feedback kind="error">{submissionFailure.message}</Feedback>
      )}
      {pending ? (
        <PendingRecovery />
      ) : (
        <form
          className={styles.form}
          aria-labelledby="generate-heading"
          onSubmit={(event) => void generate(event)}
        >
          <label htmlFor="research-ticker">Company ticker</label>
          <div className={styles.entry}>
            <input
              id="research-ticker"
              name="ticker"
              autoComplete="off"
              placeholder="e.g. AAPL"
              required
              pattern="[A-Za-z0-9]{1,10}"
              maxLength={10}
              value={ticker}
              onChange={(event) => setTicker(event.target.value)}
              disabled={closed}
            />
            <button
              className="button button--primary"
              type="submit"
              disabled={closed}
            >
              {submitting ? "Submitting…" : "Generate memo"}
              <Arrow />
            </button>
          </div>
        </form>
      )}
      <AcceptedResearchLink />
      <div className={styles.footer}>
        {defaults && <p>{defaults}</p>}
        <Link to={customResearchPath}>Customise questions</Link>
      </div>
    </Panel>
  );
}
