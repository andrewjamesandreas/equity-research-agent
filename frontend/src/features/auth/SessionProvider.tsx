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
import type { SessionUser } from "../../api/client";

type Phase = "restoring" | "authenticated" | "anonymous" | "unavailable";
interface Notice {
  kind: "info" | "success" | "error";
  message: string;
}
interface SessionContextValue {
  user: SessionUser | null;
  phase: Phase;
  notice: Notice | null;
  message: string | null;
  refresh: () => Promise<void>;
  expire: () => void;
  signIn: (username: string, password: string) => Promise<SessionUser>;
  changePassword: (
    oldPassword: string,
    newPassword: string,
    confirmation: string,
  ) => Promise<void>;
  signOut: () => Promise<void>;
}

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<SessionUser | null>(null);
  const [phase, setPhase] = useState<Phase>("restoring");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const generation = useRef(0);
  const currentUser = useRef<SessionUser | null>(null);
  const mutating = useRef(false);
  const channel = useRef<BroadcastChannel | null>(null);

  const identify = useCallback((next: SessionUser | null) => {
    currentUser.current = next;
    setUser(next);
    setPhase(next ? "authenticated" : "anonymous");
    setMessage(null);
  }, []);

  const expire = useCallback(() => {
    generation.current += 1;
    identify(null);
    setNotice({
      kind: "info",
      message:
        "Your session has ended. Sign in again to return to your research.",
    });
  }, [identify]);

  const refresh = useCallback(async () => {
    if (mutating.current) return;
    const revision = ++generation.current;
    const hadIdentity = currentUser.current !== null;
    if (!hadIdentity) setPhase("restoring");
    try {
      const next = await api.session();
      if (revision === generation.current) identify(next);
    } catch (error) {
      if (revision !== generation.current) return;
      if (error instanceof ApiError && error.status === 401) {
        identify(null);
        if (hadIdentity)
          setNotice({
            kind: "info",
            message:
              "Your session has ended. Sign in again to return to your research.",
          });
      } else {
        currentUser.current = null;
        setUser(null);
        setPhase("unavailable");
        setMessage(errorMessage(error));
      }
    }
  }, [identify]);

  useEffect(() => {
    void refresh();
    const focus = () => {
      if (
        document.visibilityState === "visible" &&
        currentUser.current !== null
      )
        void refresh();
    };
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) {
        identify(null);
        setPhase("restoring");
        void refresh();
      }
    };
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", focus);
    window.addEventListener("pageshow", restored);
    const interval = window.setInterval(focus, 60_000);
    const broadcasts =
      typeof BroadcastChannel === "undefined"
        ? null
        : new BroadcastChannel("research-session");
    channel.current = broadcasts;
    if (broadcasts)
      broadcasts.onmessage = () => {
        identify(null);
        setPhase("restoring");
        void refresh();
      };
    return () => {
      generation.current += 1;
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", focus);
      window.removeEventListener("pageshow", restored);
      window.clearInterval(interval);
      broadcasts?.close();
      channel.current = null;
    };
  }, [identify, refresh]);

  const signIn = async (username: string, password: string) => {
    const revision = ++generation.current;
    mutating.current = true;
    identify(null);
    setNotice(null);
    try {
      const next = await api.signIn(username, password);
      if (revision === generation.current) {
        identify(next);
        channel.current?.postMessage("changed");
      }
      return next;
    } finally {
      mutating.current = false;
    }
  };

  const changePassword = async (
    oldPassword: string,
    newPassword: string,
    confirmation: string,
  ) => {
    const revision = ++generation.current;
    mutating.current = true;
    try {
      await api.changePassword(oldPassword, newPassword, confirmation);
      const next = await api.session();
      if (revision === generation.current) {
        identify(next);
        setNotice({
          kind: "success",
          message:
            "Your password has been updated. Welcome to your research desk.",
        });
        channel.current?.postMessage("changed");
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expire();
      throw error;
    } finally {
      mutating.current = false;
    }
  };

  const signOut = async () => {
    generation.current += 1;
    mutating.current = true;
    identify(null);
    setNotice(null);
    try {
      await api.signOut();
      setNotice({
        kind: "success",
        message:
          "You have signed out. Your saved research is here when you return.",
      });
      channel.current?.postMessage("changed");
    } catch (error) {
      setNotice({
        kind: "error",
        message:
          "We could not confirm sign-out. Please sign in and try again before leaving a shared device.",
      });
      throw error;
    } finally {
      mutating.current = false;
    }
  };

  return (
    <SessionContext.Provider
      value={{
        user,
        phase,
        notice,
        message,
        refresh,
        expire,
        signIn,
        changePassword,
        signOut,
      }}
    >
      {children}
    </SessionContext.Provider>
  );
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (value === null) throw new Error("useSession requires SessionProvider");
  return value;
}
