import { citationKey } from "../../api/evidence";
import type {
  CitationEvidence,
  CitationIndex,
  CitationKind,
} from "../../api/evidence";

/** The rendered memo sentence that a citation control supports. */
export interface MemoClaim {
  text: string;
  location: string;
}

/** A memo citation control next to the one that is open. */
export interface AdjacentCitation {
  evidence: CitationEvidence;
  trigger: HTMLButtonElement;
  label: string;
}

/** Saved memo context read from the rendered report when a citation opens. */
export interface CitationLineage {
  claim?: MemoClaim;
  previous?: AdjacentCitation;
  next?: AdjacentCitation;
}

const markerSelector = "button[data-citation-key]";

/** Data attributes that let the panel find a memo control's saved evidence. */
export const citationControlKey = (kind: CitationKind, id: string) => ({
  "data-citation-key": citationKey(kind, id),
});

function readableText(root: Node, until?: Node): string {
  let text = "";
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (
      until &&
      until.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING
    )
      break;
    if (node.parentElement?.closest(markerSelector)) continue;
    text += node.textContent;
  }
  return text.replace(/\s+/g, " ").trim();
}

function lastSentence(text: string): string {
  const sentences = text.split(/(?<=[.!?])\s+(?=[\p{Lu}\p{N}"“(])/u);
  return sentences.at(-1) ?? "";
}

function claimText(block: Element, trigger: Element): string {
  const row = block.closest("tr");
  if (row)
    return Array.from(row.cells, (cell) => readableText(cell))
      .filter(Boolean)
      .join(" · ");
  return lastSentence(readableText(block, trigger)) || readableText(block);
}

function claimLocation(scope: Element, block: Element): string {
  const follows = (a: Node, b: Node) =>
    Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = Array.from(
    scope.querySelectorAll("h1, h2, h3, h4, [role='heading']"),
  )
    .filter((candidate) => follows(candidate, block))
    .at(-1);
  if (!heading) return "";
  const section = heading.textContent?.trim() ?? "";
  if (block.tagName !== "P") return section;
  const paragraph = Array.from(scope.querySelectorAll("p")).filter(
    (p) =>
      follows(heading, p) &&
      (p === block || follows(p, block)) &&
      !p.closest("li, table, figure"),
  ).length;
  return paragraph ? `${section} · paragraph ${paragraph}` : section;
}

function adjacent(
  index: CitationIndex,
  trigger: HTMLButtonElement | undefined,
): AdjacentCitation | undefined {
  const key = trigger?.dataset.citationKey;
  const evidence = key ? index.get(key) : undefined;
  return trigger && evidence
    ? { evidence, trigger, label: trigger.getAttribute("aria-label") ?? "" }
    : undefined;
}

/**
 * Read the claim and adjacent citations around a memo citation control.
 * Controls outside the memo article, such as chart values and question
 * citations, have no memo claim or neighbours.
 */
export function readCitationLineage(
  trigger: HTMLButtonElement,
  index: CitationIndex,
): CitationLineage {
  const scope = trigger.closest(".memo-viewer");
  if (!scope || !trigger.matches(markerSelector)) return {};
  const block = trigger.closest("p, li, td, th, blockquote");
  const text = block ? claimText(block, trigger) : "";
  const markers = Array.from(
    scope.querySelectorAll<HTMLButtonElement>(markerSelector),
  ).filter((marker) => marker.getClientRects().length > 0);
  const position = markers.indexOf(trigger);
  return {
    claim:
      block && text
        ? { text, location: claimLocation(scope, block) }
        : undefined,
    previous: position > 0 ? adjacent(index, markers[position - 1]) : undefined,
    next: position >= 0 ? adjacent(index, markers[position + 1]) : undefined,
  };
}
