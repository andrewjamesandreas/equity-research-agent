import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import { api, ApiError, errorMessage } from "../../api/client";
import type { ResearchJobListItem } from "../../api/client";
import { researchApi } from "../../api/research";
import type {
  ResearchAllowance,
  ResearchInput,
  SubmissionAck,
} from "../../api/research";
import { useSession } from "../auth/SessionProvider";
import {
  classifySubmissionFailure,
  SubmissionFailure,
} from "./submissionFailure";
import type { SubmissionOperation } from "./submissionFailure";
import { describeJob } from "./job-status";

interface PendingSubmission {
  identity: string;
  input: ResearchInput;
}
interface AcceptedSubmission extends SubmissionAck {
  custom_configuration: boolean;
}
type SubmissionFeedbackTarget = "desk" | "editor";

interface ResearchState {
  jobs: ResearchJobListItem[];
  loading: boolean;
  historyError: string | null;
  allowance: ResearchAllowance | null;
  allowanceError: string | null;
  pending: PendingSubmission | null;
  submitting: boolean;
  submissionFailure: SubmissionFailure | null;
  accepted: AcceptedSubmission | null;
  refresh: () => Promise<void>;
  refreshAfterMutation: () => Promise<void>;
  submit: (
    input: ResearchInput,
    feedbackTarget?: SubmissionFeedbackTarget,
  ) => Promise<SubmissionAck>;
  recoverPending: (replay?: boolean) => Promise<SubmissionAck | null>;
  retryInput: (jobId: string) => ResearchInput | null;
}

const Context = createContext<ResearchState | null>(null);
const storageKey = (owner: string) => `research-desk:unresolved:${owner}`;
const retryStoragePrefix = "research-desk:retry:";
const retryStorageKey = (owner: string) => `${retryStoragePrefix}${owner}`;

function storePending(owner: string, pending: PendingSubmission): void {
  const raw = JSON.stringify(pending);
  try {
    localStorage.setItem(storageKey(owner), raw);
  } catch {
    // Only optional accepted-input copies may be evicted. Unresolved identities
    // must survive so storage pressure cannot turn recovery into another charge.
    const optional: string[] = [];
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index);
      if (key?.startsWith(retryStoragePrefix)) optional.push(key);
    }
    optional.forEach((key) => localStorage.removeItem(key));
    localStorage.setItem(storageKey(owner), raw);
  }
}
function readPending(owner: string): PendingSubmission | null {
  try {
    const raw = localStorage.getItem(storageKey(owner));
    if (!raw) return null;
    const value: unknown = JSON.parse(raw);
    if (
      typeof value !== "object" ||
      value === null ||
      !("identity" in value) ||
      typeof value.identity !== "string" ||
      !/^[0-9a-f-]{36}$/i.test(value.identity) ||
      !("input" in value) ||
      typeof value.input !== "object" ||
      value.input === null ||
      !("ticker" in value.input) ||
      typeof value.input.ticker !== "string"
    )
      return null;
    if (
      "customResearchJson" in value.input &&
      typeof value.input.customResearchJson !== "string"
    )
      return null;
    if (
      "configurationYaml" in value.input &&
      typeof value.input.configurationYaml !== "string"
    )
      return null;
    return {
      identity: value.identity,
      input: {
        ticker: value.input.ticker,
        ...("customResearchJson" in value.input &&
        typeof value.input.customResearchJson === "string"
          ? { customResearchJson: value.input.customResearchJson }
          : {}),
        ...("configurationYaml" in value.input &&
        typeof value.input.configurationYaml === "string"
          ? { configurationYaml: value.input.configurationYaml }
          : {}),
      },
    };
  } catch {
    return null;
  }
}

export function ResearchProvider({ children }: { children: ReactNode }) {
  const { user, expire, refresh: refreshSession } = useSession();
  const owner = user && !user.must_change_password ? user.id : null;
  const currentOwner = useRef(owner);
  currentOwner.current = owner;
  const [stateOwner, setStateOwner] = useState<string | null>(null);
  const [jobs, setJobs] = useState<ResearchJobListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [allowance, setAllowance] = useState<ResearchAllowance | null>(null);
  const [allowanceError, setAllowanceError] = useState<string | null>(null);
  const [pending, setPending] = useState<PendingSubmission | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submissionFailure, setSubmissionFailure] =
    useState<SubmissionFailure | null>(null);
  const [accepted, setAccepted] = useState<AcceptedSubmission | null>(null);
  const active = useRef(false);
  const refreshGeneration = useRef(0);
  const refreshFlight = useRef<{
    owner: string;
    promise: Promise<void>;
  } | null>(null);

  const refresh = useCallback((): Promise<void> => {
    if (!owner) return Promise.resolve();
    if (refreshFlight.current?.owner === owner)
      return refreshFlight.current.promise;
    const generation = ++refreshGeneration.current;
    const operation: Promise<void> = Promise.allSettled([
      api.researchJobs(),
      researchApi.allowance(),
    ])
      .then(([history, budget]) => {
        if (
          currentOwner.current !== owner ||
          generation !== refreshGeneration.current
        )
          return;
        if (
          [history, budget].some(
            (item) =>
              item.status === "rejected" &&
              item.reason instanceof ApiError &&
              item.reason.status === 401,
          )
        ) {
          expire();
          return;
        }
        setLoading(false);
        if (history.status === "fulfilled") {
          setJobs(history.value);
          setHistoryError(null);
        } else setHistoryError(errorMessage(history.reason));
        if (budget.status === "fulfilled") {
          setAllowance(budget.value);
          setAllowanceError(null);
        } else {
          setAllowance(null);
          setAllowanceError(errorMessage(budget.reason));
        }
      })
      .finally(() => {
        if (refreshFlight.current?.promise === operation)
          refreshFlight.current = null;
      });
    refreshFlight.current = { owner, promise: operation };
    return operation;
  }, [owner, expire]);

  const refreshAfterMutation = useCallback(async () => {
    // A pre-mutation read may still be returning the previous status or allowance.
    const earlierRead = refreshFlight.current;
    if (earlierRead?.owner === owner) await earlierRead.promise;
    if (currentOwner.current === owner) await refresh();
  }, [owner, refresh]);

  const resolvePending = useCallback(
    async (expectedOwner: string, identity: string) => {
      const key = storageKey(expectedOwner);
      try {
        await navigator.locks.request(key, () => {
          if (
            currentOwner.current === expectedOwner &&
            readPending(expectedOwner)?.identity === identity
          )
            localStorage.removeItem(key);
        });
      } catch {
        /* A remaining record can still reconcile the same identity. */
      }
      if (currentOwner.current !== expectedOwner) return false;
      const remaining = readPending(expectedOwner);
      setPending(remaining?.identity === identity ? null : remaining);
      return true;
    },
    [],
  );

  const acknowledge = useCallback(
    async (
      result: SubmissionAck,
      expectedOwner: string,
      original: PendingSubmission,
    ) => {
      if (result.submission_id !== original.identity)
        throw new ApiError(
          0,
          "The acknowledgement does not match this submission.",
        );
      if (
        !(await resolvePending(expectedOwner, original.identity)) ||
        currentOwner.current !== expectedOwner
      )
        throw new ApiError(401, "Sign in again to recover this submission.");
      // Submission origin is required state, independent of best-effort retry
      // storage and history reads that may still be in flight on navigation.
      const accepted: AcceptedSubmission = {
        ...result,
        custom_configuration:
          original.input.customResearchJson !== undefined ||
          original.input.configurationYaml !== undefined,
      };
      if (original.input.customResearchJson) {
        try {
          // Keep just the latest custom input per account; older jobs reopen
          // the editor. Optional retry storage must never obstruct acceptance.
          localStorage.removeItem(retryStorageKey(expectedOwner));
          localStorage.setItem(
            retryStorageKey(expectedOwner),
            JSON.stringify({
              jobId: result.research_job_id,
              input: original.input,
            }),
          );
        } catch {
          /* The saved job remains usable without an optional copy. */
        }
      }
      setSubmissionFailure(null);
      setAccepted(accepted);
      void refreshAfterMutation();
      return result;
    },
    [refreshAfterMutation, resolvePending],
  );

  const reportSubmissionFailure = useCallback(
    async (
      failure: SubmissionFailure,
      expectedOwner: string,
      identity: string,
      feedbackTarget: SubmissionFeedbackTarget = "desk",
    ) => {
      if (currentOwner.current !== expectedOwner) return;
      if (failure.kind === "session_expired") {
        expire();
        return;
      }
      if (failure.kind === "rejected")
        await resolvePending(expectedOwner, identity);
      if (currentOwner.current !== expectedOwner) return;
      if (feedbackTarget === "desk" || failure.kind === "unconfirmed")
        setSubmissionFailure(failure);
      if (failure.recovery?.kind === "refresh_session") void refreshSession();
    },
    [expire, refreshSession, resolvePending],
  );

  const recoverPending = useCallback(
    async (replay = false): Promise<SubmissionAck | null> => {
      if (!owner || active.current) return null;
      const unresolved = readPending(owner);
      if (!unresolved) {
        // Another tab may have resolved the request still shown here.
        setPending(null);
        setSubmissionFailure(null);
        void refresh();
        return null;
      }
      active.current = true;
      setSubmitting(true);
      setPending(unresolved);
      setSubmissionFailure(null);
      let operation: SubmissionOperation = "reconcile";
      try {
        let result: SubmissionAck;
        try {
          result = await researchApi.reconcile(unresolved.identity);
        } catch (error) {
          if (!(error instanceof ApiError) || error.status !== 404 || !replay)
            throw error;
          if (currentOwner.current !== owner) return null;
          operation = "replay";
          result = await researchApi.submit(
            unresolved.input,
            unresolved.identity,
          );
        }
        return await acknowledge(result, owner, unresolved);
      } catch (error) {
        const failure = classifySubmissionFailure(
          error,
          operation,
          unresolved.input.customResearchJson,
        );
        await reportSubmissionFailure(failure, owner, unresolved.identity);
        if (currentOwner.current === owner && failure.kind === "rejected")
          void refresh();
        return null;
      } finally {
        active.current = false;
        if (currentOwner.current === owner) setSubmitting(false);
      }
    },
    [owner, acknowledge, refresh, reportSubmissionFailure],
  );

  useEffect(() => {
    refreshGeneration.current += 1;
    refreshFlight.current = null;
    currentOwner.current = owner;
    setStateOwner(owner);
    setJobs([]);
    setLoading(true);
    setHistoryError(null);
    setAllowance(null);
    setAllowanceError(null);
    setPending(owner ? readPending(owner) : null);
    setSubmissionFailure(null);
    setAccepted(null);
    // StrictMode repeats effect setup while the first recovery is still active.
    // Keep the controls aligned with that operation instead of enabling a no-op.
    setSubmitting(active.current);
    if (owner) {
      void refresh();
      void recoverPending();
    }
    return () => {
      currentOwner.current = null;
      refreshGeneration.current += 1;
      refreshFlight.current = null;
    };
  }, [owner, refresh, recoverPending]);

  useEffect(() => {
    if (!owner) return;
    const onFocus = () => {
      if (document.visibilityState === "visible") void refresh();
    };
    window.addEventListener("focus", onFocus);
    const interval = window.setInterval(() => {
      if (
        document.visibilityState === "visible" &&
        jobs.some((job) => describeJob(job).poll)
      )
        void refresh();
    }, 4000);
    return () => {
      window.removeEventListener("focus", onFocus);
      window.clearInterval(interval);
    };
  }, [owner, jobs, refresh]);

  const submit = async (
    input: ResearchInput,
    feedbackTarget: SubmissionFeedbackTarget = "desk",
  ): Promise<SubmissionAck> => {
    if (!owner || active.current)
      throw new SubmissionFailure(
        "A research request is already being checked.",
      );
    if (pending)
      throw new SubmissionFailure(
        "Confirm the previous request before starting another.",
      );
    const unresolved = { identity: crypto.randomUUID(), input: { ...input } };
    active.current = true;
    setSubmitting(true);
    let sending = false;
    try {
      let previous: PendingSubmission | null;
      try {
        previous = await navigator.locks.request(storageKey(owner), () => {
          if (currentOwner.current !== owner) return null;
          const existing = readPending(owner);
          // The same lock protects the read-and-delete when a request resolves.
          if (!existing) storePending(owner, unresolved);
          return existing;
        });
      } catch {
        throw new SubmissionFailure(
          "Allow this site's browser storage before submitting, so an interrupted request can be recovered safely.",
        );
      }
      if (currentOwner.current !== owner)
        throw new SubmissionFailure("Sign in again to start this submission.");
      if (previous) {
        setPending(previous);
        throw new SubmissionFailure(
          "Confirm the previous request before starting another.",
        );
      }
      setPending(unresolved);
      setSubmissionFailure(null);
      setAccepted(null);
      sending = true;
      return await acknowledge(
        await researchApi.submit(unresolved.input, unresolved.identity),
        owner,
        unresolved,
      );
    } catch (error) {
      const failure =
        error instanceof SubmissionFailure
          ? error
          : classifySubmissionFailure(
              error,
              "submit",
              unresolved.input.customResearchJson,
            );
      await reportSubmissionFailure(
        failure,
        owner,
        unresolved.identity,
        feedbackTarget,
      );
      if (
        sending &&
        currentOwner.current === owner &&
        failure.kind !== "session_expired"
      )
        void refresh();
      throw failure;
    } finally {
      active.current = false;
      if (currentOwner.current === owner) setSubmitting(false);
    }
  };

  const visible = stateOwner === owner && owner !== null;
  return (
    <Context.Provider
      value={{
        jobs: visible ? jobs : [],
        loading: !visible || loading,
        historyError: visible ? historyError : null,
        allowance: visible ? allowance : null,
        allowanceError: visible ? allowanceError : null,
        pending: visible ? pending : null,
        submitting: visible && submitting,
        submissionFailure: visible ? submissionFailure : null,
        accepted: visible ? accepted : null,
        refresh,
        refreshAfterMutation,
        submit,
        recoverPending,
        retryInput: (jobId: string) => {
          if (!visible || !owner) return null;
          try {
            const raw = localStorage.getItem(retryStorageKey(owner));
            const cached: unknown = raw ? JSON.parse(raw) : null;
            if (
              typeof cached !== "object" ||
              cached === null ||
              !("jobId" in cached) ||
              cached.jobId !== jobId ||
              !("input" in cached)
            )
              return null;
            const input = cached.input;
            if (
              typeof input === "object" &&
              input !== null &&
              "ticker" in input &&
              typeof input.ticker === "string" &&
              "customResearchJson" in input &&
              typeof input.customResearchJson === "string"
            )
              return {
                ticker: input.ticker,
                customResearchJson: input.customResearchJson,
              };
          } catch {
            /* Reopen the editor when original input is unavailable. */
          }
          return null;
        },
      }}
    >
      {children}
    </Context.Provider>
  );
}

export function useResearch(): ResearchState {
  const context = useContext(Context);
  if (!context) throw new Error("useResearch requires ResearchProvider");
  return context;
}
