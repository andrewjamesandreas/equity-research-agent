import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ApiError, errorMessage } from "../api/client";
import { researchApi } from "../api/research";
import type { SavedMemo } from "../api/research";
import { Feedback } from "../components/Primitives";
import { StatusMarker } from "../components/StatusMarker";
import { WorkspaceShell } from "../components/WorkspaceShell";
import { useSession } from "../features/auth/SessionProvider";
import { JobResults } from "../features/research-jobs/JobResults";
import { useResearch } from "../features/research-jobs/ResearchProvider";
import { describeJob } from "../features/research-jobs/job-status";
import type { JobPresentation } from "../features/research-jobs/job-status";
import styles from "./research-job.module.css";

/** The custom research page with the job's ticker filled in. */
function customResearchPath(ticker: string): string {
  return `/workspace/custom?ticker=${encodeURIComponent(ticker)}`;
}

type MemoState =
  | { kind: "loading" }
  | { kind: "missing" }
  | { kind: "error"; message: string }
  | { kind: "ready"; memo: SavedMemo };

export function ResearchJob() {
  const { jobId = "" } = useParams();
  return <ResearchJobRecord key={jobId} jobId={jobId} />;
}

function ResearchJobRecord({ jobId }: { jobId: string }) {
  const { expire } = useSession();
  const {
    jobs,
    accepted,
    loading,
    historyError,
    allowance,
    pending,
    submitting,
    submissionFailure,
    submit,
    retryInput,
    refresh,
    refreshAfterMutation,
  } = useResearch();
  const [memo, setMemo] = useState<MemoState>({ kind: "loading" });
  const [revision, setRevision] = useState(0);
  const [resuming, setResuming] = useState(false);
  const [resumeError, setResumeError] = useState<string>();
  const resumeFlight = useRef(false);
  const job =
    jobs.find((item) => item.research_job_id === jobId) ??
    (accepted?.research_job_id === jobId ? accepted : undefined);
  const presentation = job ? describeJob(job) : undefined;
  const insufficientEvidence =
    presentation?.detail.kind === "insufficientEvidence";
  const navigate = useNavigate();
  useEffect(() => {
    if (insufficientEvidence) return;
    const abort = new AbortController();
    // Status polling can finish after the saved memo. Keep its reading and
    // citation state while refreshing that same record; navigation starts fresh.
    setMemo((current) =>
      current.kind === "ready" && current.memo.research_job_id === jobId
        ? current
        : { kind: "loading" },
    );
    void researchApi
      .memo(jobId, abort.signal)
      .then((result) => {
        if (!abort.signal.aborted) setMemo({ kind: "ready", memo: result });
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else if (error instanceof ApiError && error.status === 404)
          setMemo({ kind: "missing" });
        else setMemo({ kind: "error", message: errorMessage(error) });
      });
    return () => abort.abort();
  }, [jobId, job?.status, insufficientEvidence, revision, expire]);
  const retry = async () => {
    if (!job) return;
    try {
      const original = retryInput(jobId);
      if (
        "custom_configuration" in job &&
        job.custom_configuration &&
        !original
      )
        return;
      const next = await submit(original ?? { ticker: job.ticker });
      navigate(`/workspace/jobs/${next.research_job_id}`);
    } catch {
      /* Shared submission state preserves uncertainty and the original identity. */
    }
  };
  const resume = async () => {
    if (resumeFlight.current) return;
    resumeFlight.current = true;
    setResuming(true);
    setResumeError(undefined);
    try {
      await researchApi.resumeMemo(jobId);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expire();
      else setResumeError(errorMessage(error));
    } finally {
      await refreshAfterMutation();
      resumeFlight.current = false;
      setResuming(false);
    }
  };
  const status = presentation && (
    <StatusMarker tone={presentation.tone}>{presentation.label}</StatusMarker>
  );
  const statusFeedback = historyError && (
    <Feedback kind="error">
      Status is temporarily unavailable.{" "}
      <button className="inline-button" onClick={() => void refresh()}>
        Refresh status
      </button>
    </Feedback>
  );
  const active =
    memo.kind !== "ready" &&
    memo.kind !== "error" &&
    memo.kind !== "loading" &&
    presentation?.detail.kind === "progress";
  const state =
    presentation?.detail.kind === "insufficientEvidence" ? (
      <section className={styles.state}>
        <h2 className={styles.heading}>{presentation.label}</h2>
        <p>{presentation.detail.message}</p>
      </section>
    ) : memo.kind === "error" ? (
      <div className={styles.state}>
        <Feedback kind="error">
          {memo.message}{" "}
          <button
            className="inline-button"
            onClick={() => setRevision((value) => value + 1)}
          >
            Retry memo
          </button>
        </Feedback>
      </div>
    ) : memo.kind === "loading" || (loading && !job) ? (
      <p className={styles.wait} role="status">
        Opening the research record…
      </p>
    ) : presentation?.detail.kind === "resume" ? (
      <section className={styles.state}>
        <h2 className={styles.heading}>Resume your memo</h2>
        <p>{presentation.detail.message}</p>
        <p>
          Your saved SEC and financial research will be reused. This uses no
          allowance.
        </p>
        {resumeError && <Feedback kind="error">{resumeError}</Feedback>}
        <button
          className="button button--primary"
          disabled={resuming}
          onClick={() => void resume()}
        >
          {resuming ? "Queuing memo…" : "Resume memo"}
        </button>
      </section>
    ) : presentation?.detail.kind === "progress" ? (
      <section className={styles.state} role="status">
        <h2 className={styles.heading}>{presentation.detail.heading}</h2>
        <p>
          You can leave this page and return. Your research continues in the
          background and appears in your history when ready.
        </p>
        <p className={styles.help}>
          Status updates automatically. Checking progress uses no allowance.
        </p>
        <button className="text-button" onClick={() => void refresh()}>
          Check status now
        </button>
      </section>
    ) : job && presentation?.detail.kind === "retry" ? (
      <section className={styles.state}>
        <h2 className={styles.heading}>
          This research could not be completed.
        </h2>
        {job.message && <p>{job.message}</p>}
        <p>
          The accepted job used one allowance. A fresh attempt reuses any
          retained custom questions and starts a new job and uses another.
        </p>
        {submissionFailure && (
          <Feedback kind="error">{submissionFailure.message}</Feedback>
        )}
        {submissionFailure?.recovery?.kind === "reload_defaults" &&
          retryInput(jobId) && (
            <Link to={customResearchPath(job.ticker)}>
              Reload defaults in custom research
            </Link>
          )}
        {pending ? (
          <p>
            <Link to="/workspace">
              Confirm your unresolved request before starting another.
            </Link>
          </p>
        ) : "custom_configuration" in job &&
          job.custom_configuration &&
          !retryInput(jobId) ? (
          <p>
            This browser no longer has the original request. Review current
            defaults and set your questions before another charged attempt.{" "}
            <Link to={customResearchPath(job.ticker)}>
              Open custom research
            </Link>
          </p>
        ) : (
          <button
            className="button button--primary"
            disabled={submitting || !allowance || allowance.remaining === 0}
            onClick={() => void retry()}
          >
            Try again — use 1 allowance
          </button>
        )}
        {allowance?.remaining === 0 && (
          <p>Contact your operator for more allowance.</p>
        )}
      </section>
    ) : (
      <section className={styles.state}>
        <h2 className={styles.heading}>Memo unavailable.</h2>
        <p>
          This saved memo is not available to your account yet, or the research
          record could not be found.
        </p>
        <button
          className="button button--secondary"
          onClick={() => {
            setRevision((value) => value + 1);
            void refresh();
          }}
        >
          Check again
        </button>
      </section>
    );
  const backLink = (
    <Link className={`back-link ${styles.back}`} to="/workspace">
      ← All research
    </Link>
  );
  // A saved memo opens on a full-width hero, as the public memo does.
  if (memo.kind === "ready")
    return (
      <WorkspaceShell allowance={allowance}>
        <main id="main-content" tabIndex={-1} className={styles.saved}>
          {statusFeedback && <div className="desk-width">{statusFeedback}</div>}
          <JobResults
            memo={memo.memo}
            completed={presentation?.detail.kind === "completed"}
            status={status}
            backLink={backLink}
          />
        </main>
      </WorkspaceShell>
    );
  return (
    <WorkspaceShell allowance={allowance}>
      <main
        id="main-content"
        tabIndex={-1}
        className={`desk-width desk-job ${styles.page}`}
      >
        {backLink}
        <div
          className={styles.record}
          data-lifecycle={active && presentation ? "" : undefined}
        >
          <div className={styles.intro}>
            <p className={styles.kicker}>{status}</p>
            <h1 className={styles.title}>{job?.ticker ?? "Research memo"}</h1>
            {statusFeedback}
            {state}
          </div>
          {active && presentation && <JobLifecycle current={presentation} />}
        </div>
      </main>
    </WorkspaceShell>
  );
}

/** The job statuses the API reports while a job can still make progress. */
const lifecycle = [
  {
    status: "pending",
    label: "Pending",
    detail: "Accepted and waiting for a worker to start.",
  },
  {
    status: "running",
    label: "Running",
    detail:
      "Reading the filings, answering the questions and writing the memo.",
  },
  {
    status: "completed",
    label: "Completed",
    detail: "The saved memo opens on this page.",
  },
] as const;

/**
 * The reported job statuses in order, marking the current one. A queued memo
 * belongs to a running job. Detailed pipeline steps need an API extension.
 */
function JobLifecycle({ current }: { current: JobPresentation }) {
  const position = current.status === "pending" ? 0 : 1;
  return (
    <ol className={styles.lifecycle} aria-label="Job status">
      {lifecycle.map((step, index) => (
        <li
          key={step.status}
          aria-current={index === position ? "step" : undefined}
          data-upcoming={index > position ? "" : undefined}
        >
          <StatusMarker
            tone={
              index < position
                ? "complete"
                : index === position
                  ? current.tone
                  : "empty"
            }
          >
            {step.label}
          </StatusMarker>
          <p>{step.detail}</p>
        </li>
      ))}
    </ol>
  );
}
