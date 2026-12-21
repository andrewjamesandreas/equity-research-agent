import { Link } from "react-router-dom";
import type { ResearchJobListItem } from "../../api/client";
import { StatusMarker } from "../../components/StatusMarker";
import { useResearch } from "./ResearchProvider";
import { describeJob } from "./job-status";
import type { JobPresentation } from "./job-status";
import styles from "./research-history.module.css";

const date = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
});

/** The saved message shown under a status, when the status carries one. */
function statusMessage(
  job: ResearchJobListItem,
  presentation: JobPresentation,
): string | undefined {
  const { detail } = presentation;
  if (detail.kind === "retry" || detail.kind === "insufficientEvidence")
    return job.message;
  if (detail.kind === "resume") return detail.message;
  return undefined;
}

/** The row's next step; each opens the job page, which owns the action. */
function JobAction({
  job,
  presentation,
}: {
  job: ResearchJobListItem;
  presentation: JobPresentation;
}) {
  const to = `/workspace/jobs/${job.research_job_id}`;
  const { kind } = presentation.detail;
  if (kind === "completed")
    return (
      <Link className={styles.open} to={to}>
        Open memo<span className="sr-only"> for {job.ticker}</span>{" "}
        <span aria-hidden="true">→</span>
      </Link>
    );
  if (kind === "retry" || kind === "resume")
    return (
      <Link className={styles.retry} to={to}>
        {kind === "retry" ? "Retry" : "Resume"}
        <span className="sr-only"> {job.ticker}</span>
      </Link>
    );
  return null;
}

export function ResearchHistory() {
  const { jobs, loading, historyError, refresh } = useResearch();
  const state = loading
    ? { status: "loading" as const }
    : historyError
      ? { status: "error" as const, message: historyError }
      : { status: "ready" as const, jobs };

  return (
    <section className={styles.section} aria-labelledby="history-heading">
      <div className={styles.heading}>
        <h2 id="history-heading">Research history</h2>
        <button
          className={styles.refresh}
          onClick={() => void refresh()}
          disabled={state.status === "loading"}
        >
          Refresh <span aria-hidden="true">↻</span>
        </button>
      </div>
      {state.status === "loading" && (
        <div className="history-loading" aria-busy="true">
          <p role="status">Loading your research…</p>
          <span />
          <span />
          <span />
        </div>
      )}
      {state.status === "error" && (
        <div className="history-empty history-error" role="alert">
          <span className="empty-symbol" aria-hidden="true">
            !
          </span>
          <h3>Your history is taking a moment.</h3>
          <p>{state.message}</p>
          <button
            className="button button--secondary"
            onClick={() => void refresh()}
          >
            Try again
          </button>
        </div>
      )}
      {state.status === "ready" && state.jobs.length === 0 && (
        <div className="history-empty">
          <span className="empty-symbol" aria-hidden="true">
            <svg viewBox="0 0 40 40" width="40" height="40" fill="none">
              <path
                d="M10 5h14l7 7v23H10V5Z"
                stroke="currentColor"
                strokeWidth="1.3"
              />
              <path
                d="M24 5v8h7M15 20h11M15 25h11M15 30h7"
                stroke="currentColor"
                strokeWidth="1.3"
              />
            </svg>
          </span>
          <span className="eyebrow">A clear page</span>
          <h3>Your research starts here.</h3>
          <p>
            Saved research will appear in this collection.
            <br />
            Every memo stays connected to its evidence.
          </p>
        </div>
      )}
      {state.status === "ready" && state.jobs.length > 0 && (
        <>
          {/* Explicit roles keep table semantics when narrow screens restyle
              the rows as stacked blocks. */}
          <table className={styles.table} role="table">
            <caption className="sr-only">
              Research jobs owned by your account, newest first
            </caption>
            <thead className={styles.head} role="rowgroup">
              <tr role="row">
                <th scope="col" role="columnheader">
                  Company
                </th>
                <th scope="col" role="columnheader">
                  Status
                </th>
                <th scope="col" role="columnheader">
                  Last updated
                </th>
                <th scope="col" role="columnheader">
                  <span className="sr-only">Action</span>
                </th>
              </tr>
            </thead>
            <tbody role="rowgroup">
              {state.jobs.map((job) => {
                const presentation = describeJob(job);
                const message = statusMessage(job, presentation);
                return (
                  <tr key={job.research_job_id} role="row">
                    <td className={styles.company} role="cell">
                      <div className={styles.companyInner}>
                        <span className={styles.monogram} aria-hidden="true">
                          {job.ticker.slice(0, 1)}
                        </span>
                        <span className={styles.names}>
                          <Link
                            className={styles.ticker}
                            to={`/workspace/jobs/${job.research_job_id}`}
                          >
                            {job.ticker}
                          </Link>
                          <span className={styles.kind}>
                            {job.custom_configuration
                              ? "Custom research"
                              : "Research memo"}
                          </span>
                        </span>
                      </div>
                    </td>
                    <td className={styles.status} role="cell">
                      <StatusMarker tone={presentation.tone}>
                        {presentation.label}
                      </StatusMarker>
                      {message && <p className={styles.message}>{message}</p>}
                    </td>
                    <td className={styles.updated} role="cell">
                      <time dateTime={job.last_updated}>
                        {date.format(new Date(job.last_updated))}
                      </time>
                    </td>
                    <td className={styles.action} role="cell">
                      <JobAction job={job} presentation={presentation} />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <p className={styles.note}>
            {state.jobs.length}{" "}
            {state.jobs.length === 1 ? "research job" : "research jobs"} ·
            private to your account
          </p>
        </>
      )}
    </section>
  );
}
