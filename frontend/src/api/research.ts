import { ApiError, isJobStatus, request } from "./client";
import type { JobStatus } from "./client";

export interface ResearchInput {
  ticker: string;
  configurationYaml?: string;
  customResearchJson?: string;
}
export interface ResearchQuestionInput {
  default_question_id?: string | null;
  text: string;
}
export type FilingCounts = Record<"10-K" | "10-Q" | "8-K", number>;
export interface CustomResearchInput {
  baseline_version: string;
  questions: ResearchQuestionInput[];
  filing_counts: FilingCounts;
}
export interface ResearchDefaults extends CustomResearchInput {
  limits: {
    max_questions: number;
    max_filings_per_form: number;
    max_question_characters: number;
    max_query_characters: number;
    max_configuration_bytes: number;
  };
}
export interface ResearchAllowance {
  run_limit: number;
  runs_consumed: number;
  remaining: number;
}
export interface SubmissionAck {
  research_job_id: string;
  submission_id: string;
  ticker: string;
  status: JobStatus;
  accepted: true;
  replayed: boolean;
  message?: string;
}
export interface MemoAssumption {
  premise: string;
  basis: string;
  uncertainty: string;
  implications: string;
}
export interface BacklogItem {
  question: string;
  impact: "low" | "medium" | "high";
  uncertainty: "low" | "medium" | "high";
  rationale: string;
  evidence_needed: string;
  possible_implications: string;
}
export interface SavedQuestion {
  assessmentId: string;
  category: string;
  text: string;
  status:
    "answered" | "partial" | "insufficient_evidence" | "conflicting_evidence";
  answer: string | null;
  findings: { statement: string; passageIds: string[] }[];
  conflicts: {
    description: string;
    resolved: boolean;
    explanation: string;
    passageIds: string[];
  }[];
  missing: string[];
  rationale: string;
  limitations: string[];
}

export interface SavedMemo {
  memo_id: string;
  research_job_id: string;
  ticker: string;
  research_memo: string;
  assumptions: MemoAssumption[];
  ranked_research_backlog: BacklogItem[];
  created_at: string;
  completed_at: string;
  cited_passages: unknown[];
  cited_financial_evidence?: unknown[];
  financial_analysis?: unknown;
  charts?: unknown;
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function invalid(): never {
  throw new ApiError(
    502,
    "The saved research response could not be read. Please try again.",
  );
}
function text(value: unknown): string {
  return typeof value === "string" ? value : invalid();
}
function rating(value: unknown): BacklogItem["impact"] {
  return value === "high" || value === "medium" || value === "low"
    ? value
    : invalid();
}
function timestamp(value: unknown): string {
  const result = text(value);
  return Number.isNaN(Date.parse(result)) ? invalid() : result;
}
function array(value: unknown): unknown[] {
  return Array.isArray(value) ? value : invalid();
}

function acknowledgement(value: unknown): SubmissionAck {
  if (
    !record(value) ||
    value.accepted !== true ||
    !isJobStatus(value.status) ||
    typeof value.replayed !== "boolean"
  )
    return invalid();
  return {
    research_job_id: text(value.research_job_id),
    submission_id: text(value.submission_id),
    ticker: text(value.ticker),
    status: value.status,
    accepted: true,
    replayed: value.replayed,
    message: typeof value.message === "string" ? value.message : undefined,
  };
}

export function question(value: unknown): SavedQuestion {
  if (!record(value) || !record(value.question)) return invalid();
  const coverage = value.status;
  if (
    coverage !== "answered" &&
    coverage !== "partial" &&
    coverage !== "insufficient_evidence" &&
    coverage !== "conflicting_evidence"
  )
    return invalid();
  return {
    assessmentId: text(value.assessment_id),
    category: text(value.question.category),
    text: text(value.question.research_question),
    status: coverage,
    answer: value.answer === null ? null : text(value.answer),
    findings: array(value.findings).map((item) => {
      if (!record(item)) return invalid();
      return {
        statement: text(item.statement),
        passageIds: array(item.passage_ids).map(text),
      };
    }),
    conflicts: array(value.conflicts).map((item) => {
      if (!record(item) || typeof item.resolved !== "boolean") return invalid();
      return {
        description: text(item.description),
        resolved: item.resolved,
        explanation: text(item.explanation),
        passageIds: array(item.passage_ids).map(text),
      };
    }),
    missing: array(value.missing_information).map(text),
    rationale: text(value.assessment_rationale),
    limitations: array(value.limitations).map(text),
  };
}

export function memo(value: unknown): SavedMemo {
  if (!record(value)) return invalid();
  return {
    memo_id: text(value.memo_id),
    research_job_id: text(value.research_job_id),
    ticker: text(value.ticker),
    research_memo: text(value.research_memo),
    created_at: timestamp(value.created_at),
    completed_at: timestamp(value.completed_at),
    assumptions: array(value.assumptions).map((item) => {
      if (!record(item)) return invalid();
      return {
        premise: text(item.premise),
        basis: text(item.basis),
        uncertainty: text(item.uncertainty),
        implications: text(item.implications),
      };
    }),
    ranked_research_backlog: array(value.ranked_research_backlog).map(
      (item) => {
        if (!record(item)) return invalid();
        return {
          question: text(item.question),
          impact: rating(item.impact),
          uncertainty: rating(item.uncertainty),
          rationale: text(item.rationale),
          evidence_needed: text(item.evidence_needed),
          possible_implications: text(item.possible_implications),
        };
      },
    ),
    cited_passages: array(value.cited_passages),
    ...(Array.isArray(value.charts) ? { charts: value.charts } : {}),
    ...(value.cited_financial_evidence === undefined
      ? {}
      : { cited_financial_evidence: array(value.cited_financial_evidence) }),
    ...(value.financial_analysis === undefined
      ? {}
      : { financial_analysis: value.financial_analysis }),
  };
}

function defaults(value: unknown): ResearchDefaults {
  if (
    !record(value) ||
    value.contract_version !== "custom-research/v1" ||
    !record(value.filing_counts) ||
    !record(value.limits)
  )
    return invalid();
  const counts = value.filing_counts;
  const limits = value.limits;
  const positive = (item: unknown): number =>
    typeof item === "number" && Number.isSafeInteger(item) && item > 0
      ? item
      : invalid();
  return {
    baseline_version: text(value.baseline_version),
    questions: array(value.questions).map((item) => {
      if (!record(item)) return invalid();
      return {
        default_question_id: text(item.default_question_id),
        text: text(item.text),
      };
    }),
    filing_counts: {
      "10-K": positive(counts["10-K"]),
      "10-Q": positive(counts["10-Q"]),
      "8-K": positive(counts["8-K"]),
    },
    limits: {
      max_questions: positive(limits.max_questions),
      max_filings_per_form: positive(limits.max_filings_per_form),
      max_question_characters: positive(limits.max_question_characters),
      max_query_characters: positive(limits.max_query_characters),
      max_configuration_bytes: positive(limits.max_configuration_bytes),
    },
  };
}

export const researchApi = {
  questions: async (
    jobId: string,
    signal: AbortSignal,
  ): Promise<SavedQuestion[]> =>
    array(
      await request(`/research-jobs/${encodeURIComponent(jobId)}/questions`, {
        signal,
      }),
    ).map(question),
  defaults: async (signal?: AbortSignal): Promise<ResearchDefaults> =>
    defaults(await request("/research-jobs/defaults", { signal })),
  allowance: async (signal?: AbortSignal): Promise<ResearchAllowance> => {
    const result = await request("/research-allowance", { signal });
    if (
      !record(result) ||
      ![result.run_limit, result.runs_consumed, result.remaining].every(
        (value) =>
          typeof value === "number" &&
          Number.isSafeInteger(value) &&
          value >= 0,
      )
    )
      return invalid();
    return {
      run_limit: Number(result.run_limit),
      runs_consumed: Number(result.runs_consumed),
      remaining: Number(result.remaining),
    };
  },
  submit: async (
    input: ResearchInput,
    identity: string,
  ): Promise<SubmissionAck> => {
    const body = new FormData();
    body.append("ticker", input.ticker);
    if (input.customResearchJson !== undefined)
      body.append("custom_research", input.customResearchJson);
    if (input.configurationYaml !== undefined)
      body.append(
        "sec_retrieval_configuration",
        new Blob([input.configurationYaml], { type: "application/yaml" }),
        "research.yaml",
      );
    const result = acknowledgement(
      await request("/analyze?wait=false", {
        method: "POST",
        headers: { "Idempotency-Key": identity },
        body,
      }),
    );
    if (result.submission_id !== identity) return invalid();
    return result;
  },
  reconcile: async (identity: string): Promise<SubmissionAck> =>
    acknowledgement(
      await request(
        `/research-job-submissions/${encodeURIComponent(identity)}`,
      ),
    ),
  resumeMemo: async (identity: string): Promise<void> => {
    const result = await request(
      `/research-jobs/${encodeURIComponent(identity)}/memo/resume`,
      { method: "POST" },
    );
    if (!record(result) || result.research_job_id !== identity) invalid();
  },
  memo: async (identity: string, signal?: AbortSignal): Promise<SavedMemo> =>
    memo(
      await request(`/research-jobs/${encodeURIComponent(identity)}/memo`, {
        signal,
      }),
    ),
};
