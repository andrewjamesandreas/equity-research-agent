import type { ReactNode } from "react";
import { DeskShell } from "./ResearchDesk";

export function Arrow({ className = "" }: { className?: string }) {
  return (
    <svg
      className={className}
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M4 12h15m-6-6 6 6-6 6"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function Feedback({
  children,
  kind = "info",
}: {
  children: ReactNode;
  kind?: "info" | "error" | "success";
}) {
  return (
    <div
      className={`feedback feedback--${kind}`}
      role={kind === "error" ? "alert" : "status"}
    >
      {children}
    </div>
  );
}

export function LoadingPanel({
  children = "Restoring your session…",
}: {
  children?: ReactNode;
}) {
  return (
    <DeskShell>
      <main
        id="main-content"
        tabIndex={-1}
        className="loading-panel"
        aria-busy="true"
      >
        <span className="loading-line" aria-hidden="true" />
        <p role="status">{children}</p>
      </main>
    </DeskShell>
  );
}
