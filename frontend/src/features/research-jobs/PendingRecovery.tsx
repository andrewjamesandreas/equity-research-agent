import { Link } from "react-router-dom";
import { useResearch } from "./ResearchProvider";
import styles from "./pending-recovery.module.css";

/**
 * Recovery for a request whose acceptance is unconfirmed. Both actions keep
 * the saved submission identity. Renders nothing without a pending request.
 */
export function PendingRecovery() {
  const { pending, submitting, recoverPending } = useResearch();
  if (!pending) return null;
  return (
    <div className={styles.pending}>
      <h3>Confirm your previous request.</h3>
      <p className={styles.note}>
        We’re keeping your {pending.input.ticker} request together while
        acceptance is checked.
      </p>
      <div className={styles.recovery}>
        <button
          type="button"
          className="button button--primary"
          disabled={submitting}
          onClick={() => void recoverPending()}
        >
          {submitting ? "Checking…" : "Check acceptance"}
        </button>
        <button
          type="button"
          className="text-button"
          disabled={submitting}
          onClick={() => void recoverPending(true)}
        >
          Retry original request
        </button>
      </div>
      <p className={styles.note}>
        Both actions keep the same submission identity. Accepted research is
        charged once.
      </p>
    </div>
  );
}

/** Link to the research accepted after recovery; nothing until then. */
export function AcceptedResearchLink() {
  const { accepted } = useResearch();
  if (!accepted) return null;
  return (
    <p className={styles.accepted}>
      <Link to={`/workspace/jobs/${accepted.research_job_id}`}>
        Open accepted {accepted.ticker} research{" "}
        <span aria-hidden="true">↗</span>
      </Link>
    </p>
  );
}
