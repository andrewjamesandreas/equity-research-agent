import {
  Fragment,
  useId,
  useLayoutEffect,
  useEffect,
  useRef,
  useState,
} from "react";
import { readFilingTables } from "../../api/evidence";
import type {
  FilingRange,
  FilingTable,
  PassageEvidence,
} from "../../api/evidence";

function overlaps(range: FilingRange, citation: FilingRange) {
  return range.start < citation.end && citation.start < range.end;
}

function highlighted(
  points: string[],
  range: FilingRange,
  citation: FilingRange,
) {
  if (!overlaps(range, citation))
    return points.slice(range.start, range.end).join("");
  const start = Math.max(range.start, citation.start);
  const end = Math.min(range.end, citation.end);
  return (
    <>
      {points.slice(range.start, start).join("")}
      <mark>{points.slice(start, end).join("")}</mark>
      {points.slice(end, range.end).join("")}
    </>
  );
}

function Table({
  table,
  points,
  citation,
}: {
  table: FilingTable;
  points: string[];
  citation: FilingRange;
}) {
  const captionId = useId();
  const rows = table.rows.map((row, index) => (
    <tr key={index}>
      {row.map((cell, column) => {
        const Cell = cell.header ? "th" : "td";
        return (
          <Cell
            key={column}
            colSpan={cell.colspan}
            rowSpan={cell.rowspan}
            scope={
              cell.header && index < table.headerRows && cell.colspan === 1
                ? "col"
                : undefined
            }
            className={cell.text ? undefined : "evidence-cell-empty"}
          >
            {cell.range && highlighted(points, cell.range, citation)}
          </Cell>
        );
      })}
    </tr>
  ));
  return (
    <div className="evidence-table">
      {(table.caption || table.sourceUnits) && (
        <div id={captionId} className="evidence-table-caption">
          {table.caption && highlighted(points, table.caption, citation)}
          {table.sourceUnits && <div>{table.sourceUnits}</div>}
        </div>
      )}
      <div
        className="evidence-table-scroll"
        role="region"
        aria-label="Filing table"
        tabIndex={0}
      >
        <table
          aria-labelledby={
            table.caption || table.sourceUnits ? captionId : undefined
          }
        >
          {table.headerRows > 0 && (
            <thead>{rows.slice(0, table.headerRows)}</thead>
          )}
          <tbody>{rows.slice(table.headerRows)}</tbody>
        </table>
      </div>
    </div>
  );
}

// Room the excerpt needs below its top edge to show the cited range.
const excerptSpace = 160;

/**
 * Lineage steps sit above the excerpt. When the panel starts low on the page,
 * scroll the window, then the panel, just enough to show the excerpt.
 */
function bringExcerptIntoView(context: HTMLDivElement) {
  const overflow = () =>
    context.getBoundingClientRect().top - (window.innerHeight - excerptSpace);
  if (overflow() <= 0) return;
  if (!context.closest("dialog"))
    window.scrollBy({ top: overflow(), behavior: "instant" });
  const panel = context.closest(".evidence-panel");
  if (panel && overflow() > 0) panel.scrollTop += overflow();
}

function revealCitation(context: HTMLDivElement) {
  const mark = context.querySelector("mark");
  if (!mark) return;
  // The split panel can extend below the window when the memo is at the top.
  const available =
    window.innerHeight - context.getBoundingClientRect().top - 16;
  context.style.setProperty(
    "--evidence-context-space",
    `${Math.max(128, available)}px`,
  );
  const tableScroll = mark.closest<HTMLDivElement>(".evidence-table-scroll");
  const table = mark.closest<HTMLDivElement>(".evidence-table");
  if (tableScroll && table) {
    const captionHeight =
      tableScroll.getBoundingClientRect().top -
      table.getBoundingClientRect().top;
    tableScroll.style.setProperty(
      "--evidence-table-space",
      `${Math.max(96, context.clientHeight - captionHeight)}px`,
    );
    const header = tableScroll.querySelector("thead");
    const headerHeight = header?.getBoundingClientRect().height ?? 0;
    const markRect = mark.getBoundingClientRect();
    const scrollRect = tableScroll.getBoundingClientRect();
    if (
      mark.closest("tbody") &&
      (markRect.top < scrollRect.top + headerHeight ||
        markRect.bottom > scrollRect.bottom)
    )
      tableScroll.scrollTop += markRect.top - scrollRect.top - headerHeight;
    if (markRect.left < scrollRect.left || markRect.right > scrollRect.right)
      tableScroll.scrollLeft += markRect.left - scrollRect.left;
  }

  const target = (table ?? mark).getBoundingClientRect();
  const viewport = context.getBoundingClientRect();
  if (target.top < viewport.top || target.bottom > viewport.bottom)
    context.scrollTop += target.top - viewport.top;
}

/** Load the verified table layout of a cited chunk, if it has one. */
export function useFilingTables(
  evidence: PassageEvidence | undefined,
): FilingTable[] {
  const [tables, setTables] = useState<FilingTable[]>([]);
  useEffect(() => {
    // Delimiter-free text needs no table layout.
    if (!evidence?.source.content.includes(" | ")) return;
    const controller = new AbortController();
    void readFilingTables(evidence, controller.signal)
      .then((saved) => {
        if (!controller.signal.aborted) setTables(saved);
      })
      .catch(() => {
        // The exact saved text is already visible if layout is unavailable.
      });
    return () => controller.abort();
  }, [evidence]);
  return tables;
}

/** Tables whose caption or cells contain part of the cited range. */
export function citedTables(tables: FilingTable[], evidence: PassageEvidence) {
  return tables.filter(
    (table) =>
      (table.caption && overlaps(table.caption, evidence)) ||
      table.rows.some((row) =>
        row.some((cell) => cell.range && overlaps(cell.range, evidence)),
      ),
  );
}

/**
 * Show the saved chunk scrolled to the cited range. `tablesOnly` shows just
 * the verified tables that contain the citation.
 */
export function FilingContext({
  evidence,
  tables,
  tablesOnly = false,
}: {
  evidence: PassageEvidence;
  tables: FilingTable[];
  tablesOnly?: boolean;
}) {
  const context = useRef<HTMLDivElement>(null);
  const points = Array.from(evidence.source.content);

  useLayoutEffect(() => {
    const viewport = context.current;
    if (!viewport) return;
    const reveal = () => revealCitation(viewport);
    // Wait for the split layout or phone dialog to settle before measuring.
    const frame = window.requestAnimationFrame(() => {
      bringExcerptIntoView(viewport);
      reveal();
    });
    window.addEventListener("resize", reveal);
    return () => {
      window.cancelAnimationFrame(frame);
      window.removeEventListener("resize", reveal);
    };
  }, [evidence, tables]);

  // A range containing only table separators still needs a visible exact mark.
  const cited = citedTables(tables, evidence);
  const rendered = tablesOnly
    ? cited
    : tables.filter(
        (table) => !overlaps(table, evidence) || cited.includes(table),
      );
  let end = 0;
  return (
    <div
      className="evidence-context"
      ref={context}
      role="region"
      aria-label={tablesOnly ? "Cited filing table" : "Filing context"}
      tabIndex={0}
    >
      {tablesOnly &&
        rendered.map((table) => (
          <Table
            key={table.start}
            table={table}
            points={points}
            citation={evidence}
          />
        ))}
      {!tablesOnly &&
        rendered.map((table) => {
          const before = { start: end, end: table.start };
          end = table.end;
          return (
            <Fragment key={table.start}>
              {highlighted(points, before, evidence)}
              <Table table={table} points={points} citation={evidence} />
            </Fragment>
          );
        })}
      {!tablesOnly &&
        highlighted(points, { start: end, end: points.length }, evidence)}
    </div>
  );
}
