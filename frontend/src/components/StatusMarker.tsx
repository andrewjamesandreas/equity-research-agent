import type { ReactNode } from "react";
import styles from "./status-marker.module.css";

/**
 * Marker appearance shared by job and question statuses:
 * - `complete`: solid cobalt, such as a completed job or answered question.
 * - `partial`: solid pale cobalt, such as a partially answered question.
 * - `active`: pale cobalt with a cobalt edge, such as a running job.
 * - `waiting`: solid grey, such as a pending or queued job.
 * - `attention`: hollow red, such as interrupted work or missing evidence.
 * - `alert`: solid red, such as a failed job or conflicting evidence.
 * - `empty`: hollow grey, such as an unanswered question or unknown status.
 */
export type StatusTone =
  | "complete"
  | "partial"
  | "active"
  | "waiting"
  | "attention"
  | "alert"
  | "empty";

/** Status text beside an 8 px square marker. */
export function StatusMarker({
  tone,
  children,
}: {
  tone: StatusTone;
  children: ReactNode;
}) {
  return (
    <span className={styles.status} data-tone={tone}>
      <span className={styles.marker} aria-hidden="true" />
      {children}
    </span>
  );
}
