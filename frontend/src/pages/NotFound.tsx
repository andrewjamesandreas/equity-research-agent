import { Link } from "react-router-dom";
import { DeskShell } from "../components/ResearchDesk";
import { WorkspaceShell } from "../components/WorkspaceShell";
import { useSession } from "../features/auth/SessionProvider";
import styles from "./not-found.module.css";

/** Unknown routes; signed-in readers keep their workspace header. */
export function NotFound() {
  const { user } = useSession();
  const content = (
    <main
      id="main-content"
      tabIndex={-1}
      className={`desk-width ${styles.main}`}
    >
      <p className={styles.kicker}>Page not found</p>
      <h1>This page is not on your desk.</h1>
      <p className={styles.lede}>
        The link may be old, or the research may belong to another account.
      </p>
      <div className={styles.actions}>
        <Link className="button button--primary" to="/workspace">
          Go to your workspace
        </Link>
        <Link className="button button--secondary" to="/">
          Read the Apple example
        </Link>
      </div>
    </main>
  );
  return user && !user.must_change_password ? (
    <WorkspaceShell>{content}</WorkspaceShell>
  ) : (
    <DeskShell>{content}</DeskShell>
  );
}
