import { useState } from "react";
import type { KeyboardEvent, MouseEvent } from "react";
import type { SavedQuestion } from "../api/research";
import { StatusMarker } from "./StatusMarker";
import {
  categoryLabel,
  coverageLabels,
  coverageLegend,
  coverageTones,
} from "./question-coverage";
import styles from "./question-tracker.module.css";

interface Entry {
  q: SavedQuestion;
  /** Position in the saved order, counted from 1. */
  number: number;
}

const assessmentHref = (q: SavedQuestion) => `#questions/${q.assessmentId}`;

/**
 * Question coverage: one square per saved assessment, coloured by status.
 * `full` groups squares by category with each category's answered count.
 * `compact` fills a single grid in saved order for a side panel.
 */
export function QuestionTracker({
  questions,
  selectedId,
  size = "full",
  hrefFor = assessmentHref,
  onSelect,
}: {
  /** Saved assessments in their saved order. */
  questions: readonly SavedQuestion[];
  /** Assessment ID shown as the current square. */
  selectedId?: string;
  size?: "full" | "compact";
  /** Link for each square; defaults to `#questions/<assessment ID>`. */
  hrefFor?: (q: SavedQuestion) => string;
  /** Called instead of following the link on a plain click or Enter. */
  onSelect?: (q: SavedQuestion) => void;
}) {
  const entries = questions.map((q, i) => ({ q, number: i + 1 }));
  const groups = new Map<string, Entry[]>();
  for (const entry of entries) {
    const group = groups.get(entry.q.category) ?? [];
    group.push(entry);
    groups.set(entry.q.category, group);
  }
  const ordered = size === "full" ? [...groups.values()].flat() : entries;
  const [focusId, setFocusId] = useState<string>();
  // One square is in the tab order; arrow keys move between squares.
  const tabStop =
    [focusId, selectedId].find((id) =>
      ordered.some(({ q }) => q.assessmentId === id),
    ) ?? ordered[0]?.q.assessmentId;
  const answered = questions.filter((q) => q.status === "answered").length;

  const square = ({ q, number }: Entry) => (
    <a
      key={q.assessmentId}
      href={hrefFor(q)}
      className={styles.square}
      data-status={q.status}
      data-id={q.assessmentId}
      tabIndex={q.assessmentId === tabStop ? 0 : -1}
      aria-current={q.assessmentId === selectedId ? "true" : undefined}
      aria-label={`Question ${number}: ${q.text} ${coverageLabels[q.status]}`}
      title={`${number}. ${q.text}`}
      onFocus={() => setFocusId(q.assessmentId)}
      onClick={(event: MouseEvent) => {
        if (
          !onSelect ||
          event.button !== 0 ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey
        )
          return;
        event.preventDefault();
        onSelect(q);
      }}
    />
  );

  return (
    <nav
      className={styles.tracker}
      data-size={size}
      aria-label="Question coverage"
      onKeyDown={moveFocus}
    >
      {size === "full" ? (
        <div className={styles.head}>
          <h2 className={styles.summary}>
            {answered} of {questions.length} answered in full
          </h2>
          <p className={styles.hint}>Select a square to read its answer</p>
        </div>
      ) : (
        <div className={styles.head}>
          <p className={styles.figure}>
            <strong>{answered}</strong> of {questions.length}
          </p>
          <p className={styles.hint}>answered in full from the filings</p>
        </div>
      )}
      {size === "full" ? (
        [...groups].map(([category, items]) => (
          <div className={styles.row} key={category}>
            <span className={styles.label}>{categoryLabel(category)}</span>
            <span className={styles.squares}>{items.map(square)}</span>
            <span className={styles.score}>
              {items.filter(({ q }) => q.status === "answered").length}/
              {items.length}
            </span>
          </div>
        ))
      ) : (
        <div className={styles.grid}>{entries.map(square)}</div>
      )}
    </nav>
  );
}

function moveFocus(event: KeyboardEvent<HTMLElement>) {
  const current = event.target;
  if (!(current instanceof HTMLAnchorElement)) return;
  const squares = Array.from(
    event.currentTarget.querySelectorAll<HTMLAnchorElement>("a[data-id]"),
  );
  const index = squares.indexOf(current);
  if (index < 0) return;
  let next: HTMLAnchorElement | undefined;
  if (event.key === "ArrowRight") next = squares[index + 1];
  else if (event.key === "ArrowLeft") next = squares[index - 1];
  else if (event.key === "Home") next = squares[0];
  else if (event.key === "End") next = squares.at(-1);
  else if (event.key === "ArrowDown" || event.key === "ArrowUp")
    next = verticalNeighbour(squares, current, event.key === "ArrowDown");
  else return;
  event.preventDefault();
  next?.focus();
}

// The square on the next or previous visual line nearest the current column,
// so up and down follow wrapped rows at any width.
function verticalNeighbour(
  squares: HTMLAnchorElement[],
  current: HTMLAnchorElement,
  down: boolean,
) {
  const origin = current.getBoundingClientRect();
  const lines = squares
    .map((square) => ({ square, box: square.getBoundingClientRect() }))
    .filter(({ box }) =>
      down ? box.top > origin.top + 1 : box.top < origin.top - 1,
    );
  if (!lines.length) return undefined;
  const lineTop = down
    ? Math.min(...lines.map(({ box }) => box.top))
    : Math.max(...lines.map(({ box }) => box.top));
  const line = lines.filter(({ box }) => Math.abs(box.top - lineTop) <= 1);
  const centre = origin.left + origin.width / 2;
  return line.reduce((best, item) =>
    Math.abs(item.box.left + item.box.width / 2 - centre) <
    Math.abs(best.box.left + best.box.width / 2 - centre)
      ? item
      : best,
  ).square;
}

/** The four coverage statuses as square markers, for a tracker's key. */
export function CoverageLegend() {
  const order: SavedQuestion["status"][] = [
    "answered",
    "partial",
    "conflicting_evidence",
    "insufficient_evidence",
  ];
  return (
    <ul className={styles.legend} aria-label="Coverage key">
      {order.map((status) => (
        <li key={status}>
          <StatusMarker tone={coverageTones[status]}>
            {coverageLegend[status]}
          </StatusMarker>
        </li>
      ))}
    </ul>
  );
}
