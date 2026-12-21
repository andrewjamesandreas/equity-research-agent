import type { SavedMemo } from "./research";
import { ApiError, request } from "./client";
import { resolveDisplayUnit } from "./financial-units";

export type EvidenceRecord = Readonly<Record<string, unknown>>;
export type CitationKind = "passage" | "financial";
export interface PassageEvidence {
  kind: "passage";
  id: string;
  researchJobId: string;
  scope: "memo" | "questions" | "public";
  number: number;
  excerpt: string;
  start: number;
  end: number;
  source: EvidenceRecord & { content: string };
  provenance: EvidenceRecord;
}
export interface FinancialEvidence {
  kind: "financial";
  id: string;
  number: number;
  setId: string;
  evidenceKind: "statement" | "quote" | "ttm" | "calculation" | "peer_metric";
  observation: EvidenceRecord;
  displayUnits: EvidenceRecord | undefined;
  payloads: EvidenceRecord[];
  snapshots: EvidenceRecord[];
}
export type CitationEvidence = PassageEvidence | FinancialEvidence;
export type CitationIndex = ReadonlyMap<string, CitationEvidence>;

export interface FilingRange {
  start: number;
  end: number;
}

export interface FilingTableCell {
  text: string;
  header: boolean;
  colspan: number;
  rowspan: number;
  range: FilingRange | null;
}

export interface FilingTable extends FilingRange {
  caption: FilingRange | null;
  sourceUnits?: string;
  headerRows: number;
  rows: FilingTableCell[][];
}

function range(value: unknown, limit: number): FilingRange | null {
  if (!record(value)) return null;
  const { start, end } = value;
  return typeof start === "number" &&
    typeof end === "number" &&
    Number.isSafeInteger(start) &&
    Number.isSafeInteger(end) &&
    start >= 0 &&
    start < end &&
    end <= limit
    ? { start, end }
    : null;
}

function tableCell(
  value: unknown,
  points: string[],
  parent: FilingRange,
): FilingTableCell | null {
  if (!record(value)) return null;
  const { text, header, colspan, rowspan } = value;
  if (
    typeof text !== "string" ||
    typeof header !== "boolean" ||
    typeof colspan !== "number" ||
    typeof rowspan !== "number" ||
    !Number.isSafeInteger(colspan) ||
    !Number.isSafeInteger(rowspan) ||
    colspan < 1 ||
    colspan > 1000 ||
    rowspan < 1
  )
    return null;
  const bounds = range(value, parent.end);
  if (
    text
      ? !bounds ||
        bounds.start < parent.start ||
        points.slice(bounds.start, bounds.end).join("") !== text
      : value.start !== null || value.end !== null
  )
    return null;
  return { text, header, colspan, rowspan, range: bounds };
}

function filingTable(value: unknown, points: string[]): FilingTable | null {
  if (!record(value)) return null;
  const bounds = range(value, points.length);
  const { rows, header_rows: headerRows } = value;
  if (
    !bounds ||
    !Array.isArray(rows) ||
    rows.length === 0 ||
    typeof headerRows !== "number" ||
    !Number.isSafeInteger(headerRows) ||
    headerRows < 0 ||
    headerRows > rows.length
  )
    return null;
  const caption = range(value.caption, bounds.end);
  if (value.caption !== null && (!caption || caption.start !== bounds.start))
    return null;

  const parsedRows: FilingTableCell[][] = [];
  let cursor = caption?.end ?? bounds.start;
  for (const row of rows) {
    if (!Array.isArray(row) || row.length === 0) return null;
    const cells: FilingTableCell[] = [];
    for (const raw of row) {
      const cell = tableCell(raw, points, bounds);
      if (!cell || (cell.range && cell.range.start < cursor)) return null;
      cells.push(cell);
      cursor = cell.range?.end ?? cursor;
    }
    parsedRows.push(cells);
  }
  const sourceUnits = value.source_units;
  if (sourceUnits != null && typeof sourceUnits !== "string") return null;
  return {
    ...bounds,
    caption,
    sourceUnits: sourceUnits ?? undefined,
    headerRows,
    rows: parsedRows,
  };
}

export async function readFilingTables(
  evidence: PassageEvidence,
  signal: AbortSignal,
): Promise<FilingTable[]> {
  if (evidence.scope === "public") return [];
  const job = encodeURIComponent(evidence.researchJobId);
  const passage = encodeURIComponent(evidence.id);
  const value = await request(
    `/research-jobs/${job}/${evidence.scope}/citations/${passage}/tables`,
    { signal },
  );
  if (!Array.isArray(value)) return [];
  const points = Array.from(evidence.source.content);
  const tables: FilingTable[] = [];
  let previousEnd = 0;
  for (const item of value) {
    const table = filingTable(item, points);
    if (!table || table.start < previousEnd) return [];
    tables.push(table);
    previousEnd = table.end;
  }
  return tables;
}

export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
export function records(value: unknown): EvidenceRecord[] {
  return Array.isArray(value) ? value.filter(record) : [];
}
export function evidenceDisplayUnit(
  evidence: FinancialEvidence,
  unit: unknown,
  metric: unknown,
): string {
  const published =
    typeof unit === "string" ? evidence.displayUnits?.[unit] : undefined;
  return resolveDisplayUnit(
    record(published) && typeof metric === "string"
      ? published[metric]
      : undefined,
    unit,
    metric,
  );
}
export function strings(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}
export function savedValue(value: unknown): string {
  if (typeof value === "string" && value !== "") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return "Unavailable";
}
export function sourceUrl(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  try {
    const url = new URL(value);
    return (url.protocol === "https:" || url.protocol === "http:") &&
      !url.username &&
      !url.password
      ? url.href
      : undefined;
  } catch {
    return undefined;
  }
}
function identity(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
      value,
    )
  );
}
export const citationKey = (kind: CitationKind, id: string) =>
  `${kind}:${id.toLowerCase()}`;

export function savedPassage(
  value: unknown,
  researchJobId: string,
  scope: PassageEvidence["scope"],
  number: number,
): PassageEvidence | undefined {
  if (
    !record(value) ||
    !identity(value.passage_id) ||
    typeof value.exact_excerpt !== "string" ||
    !record(value.source) ||
    typeof value.source.content !== "string" ||
    typeof value.start_offset !== "number" ||
    !Number.isSafeInteger(value.start_offset) ||
    typeof value.end_offset !== "number" ||
    !Number.isSafeInteger(value.end_offset) ||
    value.coordinate_space !== "stored_chunk_text_unicode_code_points"
  )
    return undefined;
  const points = Array.from(value.source.content);
  if (
    value.start_offset < 0 ||
    value.end_offset <= value.start_offset ||
    value.end_offset > points.length ||
    points.slice(value.start_offset, value.end_offset).join("") !==
      value.exact_excerpt
  )
    return undefined;
  return {
    kind: "passage",
    id: value.passage_id,
    researchJobId,
    scope,
    number,
    excerpt: value.exact_excerpt,
    start: value.start_offset,
    end: value.end_offset,
    source: { ...value.source, content: value.source.content },
    provenance: value,
  };
}

export async function readQuestionPassage(
  jobId: string,
  assessmentId: string,
  passageId: string,
  number: number,
  signal: AbortSignal,
): Promise<PassageEvidence> {
  const value = await request(
    `/research-jobs/${encodeURIComponent(jobId)}/questions/citations/${encodeURIComponent(passageId)}`,
    { signal },
  );
  const evidence = savedPassage(value, jobId, "questions", number);
  if (
    !evidence ||
    evidence.id !== passageId ||
    evidence.provenance.assessment_id !== assessmentId
  )
    throw new ApiError(502, "The saved filing evidence could not be read.");
  return evidence;
}

// Markers resolve only against the evidence selected for this publication.
export function memoEvidence(
  memo: SavedMemo,
  scope: "memo" | "public" = "memo",
): CitationIndex {
  const index = new Map<string, CitationEvidence>();
  const duplicates = new Set<string>();
  const add = (evidence: CitationEvidence) => {
    const key = citationKey(evidence.kind, evidence.id);
    if (index.has(key) || duplicates.has(key)) {
      index.delete(key);
      duplicates.add(key);
    } else index.set(key, evidence);
  };
  for (const [position, value] of memo.cited_passages.entries()) {
    const passage = savedPassage(
      value,
      memo.research_job_id,
      scope,
      position + 1,
    );
    if (passage) add(passage);
  }
  const analysis = memo.financial_analysis;
  for (const [position, value] of (
    memo.cited_financial_evidence ?? []
  ).entries()) {
    if (
      !record(value) ||
      !identity(value.id) ||
      !identity(value.set_id) ||
      !record(value.observation) ||
      !record(analysis) ||
      analysis.id !== value.set_id ||
      analysis.research_job_id !== memo.research_job_id ||
      (value.kind !== "statement" &&
        value.kind !== "quote" &&
        value.kind !== "ttm" &&
        value.kind !== "calculation" &&
        value.kind !== "peer_metric")
    )
      continue;
    add({
      kind: "financial",
      id: value.id,
      number: position + 1,
      setId: value.set_id,
      evidenceKind: value.kind,
      observation: value.observation,
      displayUnits: record(value.display_units)
        ? value.display_units
        : undefined,
      payloads: record(value.sources)
        ? records(value.sources.payloads).filter(
            (item) => item.research_job_id === memo.research_job_id,
          )
        : [],
      snapshots: records(value.ttm_snapshots).filter(
        (item) => item.research_job_id === memo.research_job_id,
      ),
    });
  }
  return index;
}
