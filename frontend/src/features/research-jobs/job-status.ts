import type { ResearchJobListItem } from "../../api/client";
import type { StatusTone } from "../../components/StatusMarker";

type JobStatusFields = Pick<
  ResearchJobListItem,
  "status" | "memo_recovery" | "message"
>;
type Recovery = NonNullable<JobStatusFields["memo_recovery"]>;
type DisplayStatus = JobStatusFields["status"] | Recovery["status"];

type JobDetail =
  | { kind: "progress"; heading: string }
  | { kind: "resume" | "insufficientEvidence"; message?: string }
  | { kind: "retry" | "completed" | "unknown" };

export interface JobPresentation {
  status: DisplayStatus;
  label: string;
  tone: StatusTone;
  poll: boolean;
  detail: JobDetail;
}

const presentations: Record<DisplayStatus, Omit<JobPresentation, "status">> = {
  pending: {
    label: "Pending",
    tone: "waiting",
    poll: true,
    detail: { kind: "progress", heading: "Your research is in the queue." },
  },
  running: {
    label: "Running",
    tone: "active",
    poll: true,
    detail: { kind: "progress", heading: "Following the evidence." },
  },
  completed: {
    label: "Completed",
    tone: "complete",
    poll: false,
    detail: { kind: "completed" },
  },
  failed: {
    label: "Failed",
    tone: "alert",
    poll: false,
    detail: { kind: "retry" },
  },
  insufficient_evidence: {
    label: "Insufficient evidence",
    tone: "attention",
    poll: false,
    detail: { kind: "insufficientEvidence" },
  },
  interrupted: {
    label: "Interrupted",
    tone: "attention",
    poll: false,
    detail: { kind: "resume" },
  },
  queued: {
    label: "Queued",
    tone: "waiting",
    poll: true,
    detail: { kind: "progress", heading: "Your memo is in the queue." },
  },
  delayed: {
    label: "Queue delayed",
    tone: "attention",
    poll: true,
    detail: {
      kind: "resume",
      message:
        "The memo is still waiting for a worker. You can wait or queue it again.",
    },
  },
  unknown: {
    label: "Status unavailable",
    tone: "empty",
    poll: false,
    detail: { kind: "unknown" },
  },
};

const recoveryMessages: Record<Recovery["reason"], string> = {
  memo_start_failed:
    "The memo could not start after the research inputs were saved.",
  verified_worker_failure: "Research stopped after the inputs were saved.",
  writer_interrupted: "The memo writer stopped before it saved the report.",
  dispatch_failed: "The previous attempt to queue the memo failed.",
};

export function describeJob(job: JobStatusFields): JobPresentation {
  const recovery = job.status === "running" ? job.memo_recovery : undefined;
  const status = recovery?.status ?? job.status;
  const presentation = { status, ...presentations[status] };
  if (recovery?.status === "interrupted")
    return {
      ...presentation,
      poll: recovery.reason === "writer_interrupted",
      detail: { kind: "resume", message: recoveryMessages[recovery.reason] },
    };
  if (status === "insufficient_evidence")
    return {
      ...presentation,
      detail: { kind: "insufficientEvidence", message: job.message },
    };
  return presentation;
}
