import {
  createContext,
  useCallback,
  useContext,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import type { MemoChart } from "../../api/charts";
import type { CitationEvidence, CitationIndex } from "../../api/evidence";
import { EvidencePanel } from "./EvidencePanel";
import { readCitationLineage } from "./citation-lineage";
import type { AdjacentCitation, CitationLineage } from "./citation-lineage";

type ReadingPosition = {
  trigger: HTMLButtonElement;
  top: number;
  table?: { viewport: Element; width: number };
};

interface CitationContextValue {
  index: CitationIndex;
  charts: ReadonlyMap<string, MemoChart>;
  selected: CitationEvidence | null;
  open: (evidence: CitationEvidence, trigger: HTMLButtonElement) => void;
}
const CitationContext = createContext<CitationContextValue | null>(null);
export const useCitations = () => useContext(CitationContext);

const emptyIndex: CitationIndex = new Map();
const emptyCharts: ReadonlyMap<string, MemoChart> = new Map();

export function EvidenceWorkspace({
  index = emptyIndex,
  charts = emptyCharts,
  readingTarget,
  assessmentLinks = false,
  children,
}: {
  index?: CitationIndex;
  charts?: ReadonlyMap<string, MemoChart>;
  readingTarget?: string;
  assessmentLinks?: boolean;
  children: ReactNode;
}) {
  const sequence = useRef(0);
  const position = useRef<ReadingPosition | null>(null);
  const [selection, setSelection] = useState<{
    evidence: CitationEvidence;
    trigger: HTMLButtonElement;
    lineage: CitationLineage;
    sequence: number;
  } | null>(null);
  useLayoutEffect(() => {
    setSelection(null);
  }, [readingTarget]);
  const open = useCallback(
    (evidence: CitationEvidence, trigger: HTMLButtonElement) => {
      const viewport = trigger.closest(".memo-table-scroll");
      position.current = {
        trigger,
        top: trigger.getBoundingClientRect().top,
        table: viewport ? { viewport, width: viewport.clientWidth } : undefined,
      };
      setSelection({
        evidence,
        trigger,
        lineage: readCitationLineage(trigger, index),
        sequence: ++sequence.current,
      });
    },
    [index],
  );
  const step = useCallback(
    (target: AdjacentCitation) => {
      if (!target.trigger.isConnected) return;
      target.trigger.scrollIntoView({ block: "nearest" });
      open(target.evidence, target.trigger);
    },
    [open],
  );
  const close = useCallback(() => {
    const trigger = selection?.trigger;
    if (trigger?.isConnected) {
      position.current = { trigger, top: trigger.getBoundingClientRect().top };
    }
    setSelection(null);
  }, [selection]);

  useLayoutEffect(() => {
    const previous = position.current;
    position.current = null;
    if (!previous?.trigger.isConnected) return;
    if (!selection) previous.trigger.focus({ preventScroll: true });
    // Only the split view narrows the table. Keep the figure beside its marker.
    const table = previous.table;
    if (table && table.viewport.clientWidth < table.width) {
      const bounds = table.viewport.getBoundingClientRect();
      const cell = previous.trigger.closest("td, th")?.getBoundingClientRect();
      const target =
        cell && cell.width <= table.viewport.clientWidth
          ? cell
          : previous.trigger.getBoundingClientRect();
      if (target.right > bounds.right)
        table.viewport.scrollLeft += Math.ceil(target.right - bounds.right);
      else if (target.left < bounds.left)
        table.viewport.scrollLeft -= Math.ceil(bounds.left - target.left);
    }
    // Opening or closing the split view reflows the report above the marker.
    window.scrollBy({
      top: previous.trigger.getBoundingClientRect().top - previous.top,
      behavior: "instant",
    });
  }, [selection]);
  return (
    <CitationContext.Provider
      value={{ index, charts, selected: selection?.evidence ?? null, open }}
    >
      <div className="citation-workspace">
        {children}
        {selection && (
          <EvidencePanel
            key={selection.sequence}
            evidence={selection.evidence}
            lineage={selection.lineage}
            step={step}
            close={close}
            assessmentLinks={assessmentLinks}
          />
        )}
      </div>
    </CitationContext.Provider>
  );
}
