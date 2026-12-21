import type { SavedQuestion } from "../api/research";
import type { StatusTone } from "./StatusMarker";

type Coverage = SavedQuestion["status"];

export const coverageTones: Record<Coverage, StatusTone> = {
  answered: "complete",
  partial: "partial",
  insufficient_evidence: "empty",
  conflicting_evidence: "alert",
};

/** Full status wording for a question row or answer panel. */
export const coverageLabels: Record<Coverage, string> = {
  answered: "Answered",
  partial: "Partially answered",
  insufficient_evidence: "Insufficient evidence",
  conflicting_evidence: "Conflicting evidence",
};

/** Short wording for the tracker legend. */
export const coverageLegend: Record<Coverage, string> = {
  answered: "Answered",
  partial: "Partial",
  conflicting_evidence: "Conflicting",
  insufficient_evidence: "Insufficient",
};

export const categoryLabel = (value: string) =>
  value.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());

/** Distinct saved passages cited by the question's findings and conflicts. */
export const citedPassageIds = (q: SavedQuestion) => [
  ...new Set(
    [...q.findings, ...q.conflicts].flatMap((item) => item.passageIds),
  ),
];

/**
 * Plain-text summary of the saved answer, or of the first evidence gap. Keeps
 * the prose before any table or list and shortens it to `limit` characters.
 */
export function answerSummary(q: SavedQuestion, limit: number) {
  const fallback = "The selected evidence did not support an answer.";
  const text = q.answer ?? q.missing[0] ?? fallback;
  const prose =
    text
      .split(/\n(?:\s*\||\s*[-*]\s|\s*\d+\.\s)/, 1)[0]
      .replace(/\*\*|__|`/g, "")
      .replace(/^#+\s*/gm, "")
      .replace(/\s+/g, " ")
      .trim() || fallback;
  return prose.length <= limit
    ? prose
    : prose.slice(0, limit).replace(/\s+\S*$/, "") + "…";
}
