import { ApiError } from "../../api/client";

export type SubmissionOperation = "submit" | "reconcile" | "replay";

type SubmissionRecovery =
  | { kind: "reload_defaults"; baselineVersion: string | undefined }
  | { kind: "refresh_session" };

export class SubmissionFailure extends Error {
  constructor(
    message: string,
    readonly kind:
      "local" | "rejected" | "unconfirmed" | "session_expired" = "local",
    readonly recovery?: SubmissionRecovery,
  ) {
    super(message);
    this.name = "SubmissionFailure";
  }
}

function readBaselineVersion(
  customResearchJson: string | undefined,
): string | undefined {
  if (!customResearchJson) return undefined;
  try {
    const request: unknown = JSON.parse(customResearchJson);
    if (
      typeof request === "object" &&
      request !== null &&
      "baseline_version" in request &&
      typeof request.baseline_version === "string"
    )
      return request.baseline_version;
  } catch {
    // A malformed saved input cannot identify an editor's baseline.
  }
  return undefined;
}

export function classifySubmissionFailure(
  error: unknown,
  operation: SubmissionOperation,
  customResearchJson: string | undefined,
): SubmissionFailure {
  const { status, reason } = error instanceof ApiError ? error : {};
  if (status === 401)
    return new SubmissionFailure(
      "Sign in again to return to your research.",
      "session_expired",
    );
  if (status === 403 && reason === "password_change_required") {
    const checking = operation === "reconcile";
    return new SubmissionFailure(
      checking
        ? "Change your password before checking acceptance of the original request."
        : "Change your password before submitting research.",
      checking ? "unconfirmed" : "rejected",
      { kind: "refresh_session" },
    );
  }
  // A failed lookup tells us nothing about the original request's acceptance.
  if (operation !== "reconcile") {
    if (status === 503 && reason === "submissions_paused")
      return new SubmissionFailure(
        "New research is paused while the service is updated. Try again in a few minutes.",
        "rejected",
      );
    if (status === 403 && reason === "allowance_exhausted")
      return new SubmissionFailure(
        "Your allowance is exhausted. Contact your operator to request more research.",
        "rejected",
      );
    if (status === 403 && reason === "origin_mismatch")
      return new SubmissionFailure(
        "The service rejected this page's address. Open the research desk from its usual address or contact your operator.",
        "rejected",
      );
    if (status === 409 && reason === "stale_defaults")
      return new SubmissionFailure(
        "Research defaults changed. Load current defaults in custom research and review your questions before submitting.",
        "rejected",
        {
          kind: "reload_defaults",
          baselineVersion: readBaselineVersion(customResearchJson),
        },
      );
    if (status === 409 && reason === "submission_identity_conflict")
      return new SubmissionFailure(
        "This submission identity was already used for different research. Check your research history before trying again.",
        "rejected",
      );
    if (status === 400 || status === 403 || status === 409 || status === 422)
      return new SubmissionFailure(
        "The research request was rejected. Review your request and try again.",
        "rejected",
      );
  }
  return new SubmissionFailure(
    operation === "submit"
      ? "The response was interrupted. Your request may already be accepted. Check acceptance before starting more research."
      : "Acceptance is still unconfirmed. Check again, or retry the original request with the same submission identity.",
    "unconfirmed",
  );
}
