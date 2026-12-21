import { HeroBand } from "../components/HeroBand";
import { Feedback } from "../components/Primitives";
import { WorkspaceShell } from "../components/WorkspaceShell";
import { useSession } from "../features/auth/SessionProvider";
import { DefaultMemoForm } from "../features/research-jobs/DefaultMemoForm";
import { ResearchHistory } from "../features/research-jobs/ResearchHistory";
import { useResearch } from "../features/research-jobs/ResearchProvider";
import { WorkspaceSummary } from "../features/research-jobs/WorkspaceSummary";

export function Workspace() {
  const { notice } = useSession();
  const { allowance } = useResearch();
  return (
    <WorkspaceShell allowance={allowance}>
      <main id="main-content" tabIndex={-1} className="desk-workspace">
        <HeroBand
          kicker="Research workspace"
          title="Your research desk."
          lede="Generate a cited memo for any listed company, or return to the evidence behind an earlier one."
          aside={<DefaultMemoForm />}
          narrowHides={["lede"]}
        />
        <div className="desk-width">
          {notice && <Feedback kind={notice.kind}>{notice.message}</Feedback>}
          <WorkspaceSummary />
          <ResearchHistory />
        </div>
      </main>
    </WorkspaceShell>
  );
}
