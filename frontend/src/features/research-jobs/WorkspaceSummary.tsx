import type { ResearchJobListItem } from "../../api/client";
import { KeyFigures } from "../../components/KeyFigures";
import type { KeyFigure } from "../../components/KeyFigures";
import { useResearch } from "./ResearchProvider";
import { describeJob } from "./job-status";
import type { JobPresentation } from "./job-status";

type SummaryGroup = "completed" | "inProgress" | "attention";

const groups: Partial<Record<JobPresentation["status"], SummaryGroup>> = {
  completed: "completed",
  pending: "inProgress",
  running: "inProgress",
  queued: "inProgress",
  failed: "attention",
  insufficient_evidence: "attention",
  interrupted: "attention",
  delayed: "attention",
};

/** Counts the saved history by outcome; an unfamiliar status counts nowhere. */
function summariseJobs(
  jobs: ResearchJobListItem[],
): Record<SummaryGroup, number> {
  const counts = { completed: 0, inProgress: 0, attention: 0 };
  for (const job of jobs) {
    const group = groups[describeJob(job).status];
    if (group) counts[group] += 1;
  }
  return counts;
}

/**
 * Summary counts under the workspace hero. Job counts appear once the saved
 * history has loaded, and the allowance once it has been read; nothing is
 * shown in their place before then. Phones leave the counts out, as the
 * history below lists the same jobs.
 */
export function WorkspaceSummary() {
  const { jobs, loading, historyError, allowance } = useResearch();
  const figures: KeyFigure[] = [];
  if (!loading && !historyError) {
    const counts = summariseJobs(jobs);
    figures.push(
      { label: "Memos completed", value: counts.completed },
      { label: "In progress", value: counts.inProgress },
      { label: "Need attention", value: counts.attention },
    );
  }
  if (allowance)
    figures.push({
      label: "Memos left",
      value: `${allowance.remaining} of ${allowance.run_limit}`,
    });
  if (figures.length === 0) return null;
  return (
    <div className="workspace-summary">
      <KeyFigures figures={figures} label="Research summary" />
    </div>
  );
}
