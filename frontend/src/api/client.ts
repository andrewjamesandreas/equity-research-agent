import type { BrowserApiPath } from "./routes";

export interface SessionUser {
  id: string;
  username: string;
  email: string;
  must_change_password: boolean;
}

export type JobStatus =
  "pending" | "running" | "completed" | "failed" | "insufficient_evidence";

interface MemoRecovery {
  status: "interrupted" | "queued" | "delayed";
  reason:
    | "memo_start_failed"
    | "verified_worker_failure"
    | "dispatch_failed"
    | "writer_interrupted";
}

export interface ResearchJobListItem {
  research_job_id: string;
  ticker: string;
  status: JobStatus | "unknown";
  last_updated: string;
  custom_configuration?: boolean;
  message?: string;
  memo_recovery?: MemoRecovery;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly reason?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function responseError(response: Response, value: unknown): ApiError {
  const { status } = response;
  const fallback =
    status >= 500
      ? "The research service is temporarily unavailable. Please try again."
      : "The request could not be completed. Please try again.";
  return new ApiError(
    status,
    record(value) && typeof value.detail === "string" ? value.detail : fallback,
    response.headers.get("Research-Rejection-Reason") ?? undefined,
  );
}

export async function request(
  path: BrowserApiPath,
  init: RequestInit = {},
): Promise<unknown> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      headers,
      credentials: "same-origin",
      mode: "same-origin",
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError")
      throw error;
    throw new ApiError(
      0,
      "We could not reach the research service. Please try again.",
    );
  }
  if (response.status === 204) return null;
  let value: unknown;
  try {
    value = await response.json();
  } catch {
    throw new ApiError(
      response.status,
      "The research service returned an unreadable response. Please try again.",
    );
  }
  if (!response.ok) throw responseError(response, value);
  return value;
}

function user(value: unknown): SessionUser {
  if (
    !record(value) ||
    typeof value.id !== "string" ||
    typeof value.username !== "string" ||
    typeof value.email !== "string" ||
    typeof value.must_change_password !== "boolean"
  ) {
    throw new ApiError(
      502,
      "Your session could not be read. Please try again.",
    );
  }
  return {
    id: value.id,
    username: value.username,
    email: value.email,
    must_change_password: value.must_change_password,
  };
}

export function isJobStatus(value: unknown): value is JobStatus {
  return (
    value === "pending" ||
    value === "running" ||
    value === "completed" ||
    value === "failed" ||
    value === "insufficient_evidence"
  );
}

function memoRecovery(value: unknown): MemoRecovery | undefined {
  if (
    !record(value) ||
    (value.status !== "interrupted" &&
      value.status !== "queued" &&
      value.status !== "delayed") ||
    (value.reason !== "memo_start_failed" &&
      value.reason !== "verified_worker_failure" &&
      value.reason !== "dispatch_failed" &&
      value.reason !== "writer_interrupted")
  )
    return undefined;
  return { status: value.status, reason: value.reason };
}

function jobs(value: unknown): ResearchJobListItem[] {
  if (!Array.isArray(value))
    throw new ApiError(
      502,
      "Your research history could not be read. Please try again.",
    );
  return value.map((item: unknown) => {
    if (
      !record(item) ||
      typeof item.research_job_id !== "string" ||
      typeof item.ticker !== "string" ||
      typeof item.status !== "string" ||
      typeof item.last_updated !== "string" ||
      Number.isNaN(Date.parse(item.last_updated))
    ) {
      throw new ApiError(
        502,
        "Your research history could not be read. Please try again.",
      );
    }
    return {
      research_job_id: item.research_job_id,
      ticker: item.ticker,
      status: isJobStatus(item.status) ? item.status : "unknown",
      last_updated: item.last_updated,
      custom_configuration: item.custom_configuration === true,
      message: typeof item.message === "string" ? item.message : undefined,
      memo_recovery: memoRecovery(item.memo_recovery),
    };
  });
}

export const api = {
  session: async (): Promise<SessionUser> =>
    user(await request("/auth/session")),
  signIn: async (username: string, password: string): Promise<SessionUser> =>
    user(
      await request("/auth/session", {
        method: "POST",
        body: new URLSearchParams({ username, password }),
      }),
    ),
  signOut: async (): Promise<void> => {
    await request("/auth/session", { method: "DELETE" });
  },
  changePassword: async (
    oldPassword: string,
    newPassword: string,
    confirmation: string,
  ): Promise<void> => {
    await request("/trial/change_password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        old_password: oldPassword,
        new_password: newPassword,
        retyped_new_password: confirmation,
      }),
    });
  },
  researchJobs: async (signal?: AbortSignal): Promise<ResearchJobListItem[]> =>
    jobs(await request("/research-jobs", { signal })),
};

export function errorMessage(error: unknown): string {
  return error instanceof ApiError
    ? error.message
    : "Something went wrong. Please try again.";
}
