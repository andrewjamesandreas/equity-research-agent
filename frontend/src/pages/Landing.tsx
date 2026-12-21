import { useEffect, useState } from "react";
import type { SavedMemo } from "../api/research";
import { DeskShell } from "../components/ResearchDesk";
import { PublicHeader } from "../components/SiteHeader";
import { useSession } from "../features/auth/SessionProvider";
import { JobResults } from "../features/research-jobs/JobResults";
import { applePublication, loadMemo } from "./apple/publication";

export function Landing() {
  const { user } = useSession();
  const [memo, setMemo] = useState<SavedMemo>();
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let current = true;
    setFailed(false);
    void loadMemo()
      .then((result) => {
        if (current) setMemo(result);
      })
      .catch(() => {
        if (current) setFailed(true);
      });
    return () => {
      current = false;
    };
  }, [revision]);
  return (
    <DeskShell
      header={
        <PublicHeader
          action={
            user
              ? { label: "Workspace", to: "/workspace" }
              : { label: "Sign in", to: "/sign-in" }
          }
        />
      }
    >
      <main id="main-content" tabIndex={-1}>
        <JobResults
          memo={memo}
          completed
          publication={applePublication}
          loadingNotice={
            failed ? (
              <p role="alert">
                The saved Apple research could not be loaded.{" "}
                <button onClick={() => setRevision((n) => n + 1)}>
                  Try again
                </button>
              </p>
            ) : (
              <p role="status">Loading saved research…</p>
            )
          }
        />
      </main>
    </DeskShell>
  );
}
