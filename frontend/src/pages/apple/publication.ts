import {
  memo,
  question,
  type SavedMemo,
  type SavedQuestion,
} from "../../api/research";
import { record, savedPassage, type PassageEvidence } from "../../api/evidence";
import memoUrl from "./memo.json?url";
import questionsUrl from "./questions.json?url";
import passagesUrl from "./question-passages.json?url";

// These bundled assets belong to one published example. URL fragments never select a file or a job.
async function load(url: string): Promise<unknown> {
  const response = await fetch(url, { credentials: "omit" });
  if (!response.ok)
    throw new Error("The Apple research example could not be loaded.");
  return response.json();
}

export async function loadMemo(): Promise<SavedMemo> {
  const value = await load(memoUrl);
  if (!record(value) || !Array.isArray(value.cited_financial_evidence))
    throw new Error("Invalid public memo");
  const references = value.cited_financial_evidence.map((ref) => {
    if (!record(ref)) throw new Error("Invalid public financial reference");
    return {
      ...ref,
      sources: value.sources,
      ttm_snapshots: value.ttm_snapshots,
    };
  });
  return memo({ ...value, cited_financial_evidence: references });
}

export async function loadQuestions(): Promise<SavedQuestion[]> {
  const rows = await load(questionsUrl);
  if (!Array.isArray(rows)) throw new Error("Invalid public assessments");
  return rows.map(question);
}

let extraPassages: Promise<Record<string, unknown>> | undefined;
export async function loadQuestionPassage(
  job: string,
  assessment: string,
  id: string,
  number: number,
): Promise<PassageEvidence> {
  extraPassages ??= load(passagesUrl)
    .then((rows) => {
      if (!record(rows)) throw new Error("Invalid public filing evidence");
      return rows;
    })
    .catch((error: unknown) => {
      extraPassages = undefined;
      throw error;
    });
  const rows = await extraPassages;
  const entry = savedPassage(rows[id], job, "public", number);
  if (
    !entry ||
    entry.id !== id ||
    entry.provenance.assessment_id !== assessment
  )
    throw new Error("This filing excerpt could not be opened.");
  return entry;
}

const sections = [
  ["overview", "Investment view"],
  ["demand", "iPhone & Services"],
  ["margins", "Margins & investment"],
  ["cash", "Cash generation"],
  ["valuation", "Relative valuation"],
  ["outlook", "Outlook"],
  ["notes", "Supporting notes"],
] as const;

const filings = [
  {
    form: "10-K",
    period: "26 Sep 2026",
    date: "26 September 2026",
    url: "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm",
  },
  {
    form: "10-Q",
    period: "27 Jun 2026",
    date: "27 June 2026",
    url: "https://www.sec.gov/Archives/edgar/data/320193/000032019326000020/aapl-20260627.htm",
  },
] as const;

export const applePublication = {
  ticker: "AAPL",
  company: "Apple Inc.",
  sourceLabel: "Apple",
  sections,
  filings,
  questions: loadQuestions,
  passage: loadQuestionPassage,
};
