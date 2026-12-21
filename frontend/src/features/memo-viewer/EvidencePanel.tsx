import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import type {
  CitationEvidence,
  FilingTable,
  FinancialEvidence,
  PassageEvidence,
} from "../../api/evidence";
import { savedValue, sourceUrl } from "../../api/evidence";
import type {
  AdjacentCitation,
  CitationLineage,
  MemoClaim,
} from "./citation-lineage";
import { financialSteps, LineageSteps, passageSteps } from "./CitationLineage";
import { FinancialCitation } from "./FinancialCitation";
import { financialTitle } from "./financial-display";
import { citedTables, FilingContext, useFilingTables } from "./FilingContext";
import styles from "./evidence-panel.module.css";

function Fields({
  values,
}: {
  values: ReadonlyArray<readonly [string, unknown]>;
}) {
  return (
    <dl className="evidence-fields">
      {values.map(([label, value]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{savedValue(value)}</dd>
        </div>
      ))}
    </dl>
  );
}
type View = "lineage" | "table" | "context";
const viewNames: Record<View, string> = {
  lineage: "Lineage",
  table: "Filing table",
  context: "Context",
};

function SourceLink({ evidence }: { evidence: PassageEvidence }) {
  const url = sourceUrl(evidence.source.source_url);
  return url ? (
    <a
      className="evidence-source-link"
      href={url}
      target="_blank"
      rel="noopener noreferrer"
    >
      Open saved filing source ↗
    </a>
  ) : (
    <p className="evidence-unavailable">Source link unavailable.</p>
  );
}

function SecEvidence({
  evidence,
  claim,
  view,
  tables,
  close,
  assessmentLinks,
}: {
  evidence: PassageEvidence;
  claim: MemoClaim | undefined;
  view: View;
  tables: FilingTable[];
  close: () => void;
  assessmentLinks: boolean;
}) {
  const { source } = evidence;
  const cited = citedTables(tables, evidence);
  if (view === "table")
    return (
      <section className={styles.section}>
        <h3 className={styles.label}>Filing table</h3>
        <FilingContext evidence={evidence} tables={cited} tablesOnly />
      </section>
    );
  if (view === "context")
    return (
      <section className={styles.section}>
        <h3 className={styles.label}>Filing details</h3>
        <Fields
          values={[
            ["Document", source.document_name],
            ["Filing date", source.filing_date],
            ["Reporting period", source.reporting_period],
            ["Section", source.section_heading ?? source.section_path],
            ["Accession", source.accession_number],
            ["CIK", source.cik],
          ]}
        />
        <SourceLink evidence={evidence} />
      </section>
    );
  return (
    <>
      <LineageSteps steps={passageSteps(evidence, claim, cited.length > 0)} />
      <section className={styles.section}>
        <h3 className={styles.label}>Filing excerpt</h3>
        <FilingContext evidence={evidence} tables={tables} />
        <SourceLink evidence={evidence} />
        {assessmentLinks &&
          typeof evidence.provenance.assessment_id === "string" && (
            <a
              className="assessment-source-link"
              onClick={close}
              href={`#questions/${evidence.provenance.assessment_id}`}
            >
              Inspect this assessment →
            </a>
          )}
      </section>
    </>
  );
}

function FinancialEvidenceView({
  evidence,
  claim,
}: {
  evidence: FinancialEvidence;
  claim: MemoClaim | undefined;
}) {
  return (
    <>
      <LineageSteps steps={financialSteps(evidence, claim)} />
      <section className={styles.section}>
        <FinancialCitation evidence={evidence} />
      </section>
    </>
  );
}

function AdjacentLinks({
  lineage,
  step,
}: {
  lineage: CitationLineage;
  step: (target: AdjacentCitation) => void;
}) {
  const { previous, next } = lineage;
  if (!previous && !next) return null;
  return (
    <nav className={styles.adjacent} aria-label="Adjacent citations">
      {previous && (
        <button
          type="button"
          className={styles.previous}
          aria-label={`Previous: ${previous.label}`}
          onClick={() => step(previous)}
        >
          <span aria-hidden="true">←</span> {previous.label}
        </button>
      )}
      {next && (
        <button
          type="button"
          className={styles.next}
          aria-label={`Next: ${next.label}`}
          onClick={() => step(next)}
        >
          {next.label} <span aria-hidden="true">→</span>
        </button>
      )}
    </nav>
  );
}

const narrowViewport = "(max-width: 760px)";

function subscribeToViewport(change: () => void) {
  const query = window.matchMedia(narrowViewport);
  query.addEventListener("change", change);
  return () => query.removeEventListener("change", change);
}

function isNarrowViewport() {
  return window.matchMedia(narrowViewport).matches;
}

export function EvidencePanel({
  evidence,
  lineage,
  step,
  close,
  assessmentLinks,
}: {
  evidence: CitationEvidence;
  lineage: CitationLineage;
  step: (target: AdjacentCitation) => void;
  close: () => void;
  assessmentLinks: boolean;
}) {
  const passage = evidence.kind === "passage" ? evidence : undefined;
  const tables = useFilingTables(passage);
  const [view, setView] = useState<View>("lineage");
  const views: View[] = passage
    ? citedTables(tables, passage).length
      ? ["lineage", "table", "context"]
      : ["lineage", "context"]
    : [];
  const isNarrow = useSyncExternalStore(subscribeToViewport, isNarrowViewport);
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    heading.current?.focus({ preventScroll: true });
    return () => modal?.close();
  }, [isNarrow]);
  useEffect(() => {
    if (isNarrow) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault();
        close();
      }
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [close, isNarrow]);
  const panel = (
    <aside
      id="citation-evidence"
      className="evidence-panel"
      aria-label="Citation evidence"
    >
      <div className="evidence-panel-header">
        <div className={styles.heading}>
          <h2 tabIndex={-1} ref={heading}>
            {`Citation ${evidence.number} · `}
            {evidence.kind === "passage"
              ? `SEC filing · ${savedValue(evidence.source.form_type)}`
              : financialTitle(evidence)}
          </h2>
          <button
            className="evidence-close"
            type="button"
            onClick={close}
            aria-label="Close citation evidence"
          >
            Close <span aria-hidden="true">×</span>
          </button>
        </div>
        {views.length > 1 && (
          <div className={styles.views} role="group" aria-label="Evidence view">
            {views.map((name) => (
              <button
                key={name}
                type="button"
                aria-pressed={view === name}
                onClick={() => setView(name)}
              >
                {viewNames[name]}
              </button>
            ))}
          </div>
        )}
      </div>
      {passage ? (
        <SecEvidence
          evidence={passage}
          claim={lineage.claim}
          view={views.includes(view) ? view : "lineage"}
          tables={tables}
          close={close}
          assessmentLinks={assessmentLinks}
        />
      ) : (
        evidence.kind === "financial" && (
          <FinancialEvidenceView evidence={evidence} claim={lineage.claim} />
        )
      )}
      <AdjacentLinks lineage={lineage} step={step} />
    </aside>
  );
  return isNarrow ? (
    <dialog
      ref={dialog}
      className="evidence-panel-modal"
      aria-label="Citation evidence"
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
    >
      {panel}
    </dialog>
  ) : (
    panel
  );
}
