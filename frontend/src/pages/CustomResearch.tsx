import { Link, useSearchParams } from "react-router-dom";
import { WorkspaceShell } from "../components/WorkspaceShell";
import { useSession } from "../features/auth/SessionProvider";
import { CustomResearchForm } from "../features/research-jobs/CustomResearchForm";
import { useResearch } from "../features/research-jobs/ResearchProvider";
import styles from "./custom-research.module.css";

/** Custom research (board R8): the question editor beside its run panel. */
export function CustomResearch() {
  const [params] = useSearchParams();
  const { user } = useSession();
  const { allowance } = useResearch();
  return (
    <WorkspaceShell allowance={allowance}>
      <main
        id="main-content"
        tabIndex={-1}
        className={`desk-width ${styles.page}`}
      >
        <Link className="back-link" to="/workspace">
          ← Workspace
        </Link>
        <CustomResearchForm
          key={user?.id}
          initialTicker={params.get("ticker") ?? ""}
          intro={
            <>
              <h1 className={styles.title}>Custom research</h1>
              <p className={styles.lede}>
                Keep the questions that matter, reword them, or add your own.
                Unchanged questions keep their curated searches; edited and new
                ones search every selected filing type.
              </p>
            </>
          }
        />
      </main>
    </WorkspaceShell>
  );
}
