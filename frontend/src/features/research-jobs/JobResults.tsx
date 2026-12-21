import { Fragment, useEffect, useMemo, useState } from "react";
import { useLocation } from "react-router-dom";
import { ApiError, errorMessage } from "../../api/client";
import { memoCharts } from "../../api/charts";
import {
  memoEvidence,
  readQuestionPassage,
  sourceUrl,
  type CitationIndex,
} from "../../api/evidence";
import {
  researchApi,
  type SavedMemo,
  type SavedQuestion,
} from "../../api/research";
import { HeroBand } from "../../components/HeroBand";
import { KeyFigures } from "../../components/KeyFigures";
import { CoverageLegend } from "../../components/QuestionTracker";
import { Feedback } from "../../components/Primitives";
import { useSession } from "../auth/SessionProvider";
import { EvidenceWorkspace } from "../memo-viewer/CitationWorkspace";
import { MemoViewer } from "../memo-viewer/MemoViewer";
import { memoOutline, type SectionNames } from "../memo-viewer/memo-outline";
import { CoverageColumn, MemoHero, MemoRail } from "../memo-viewer/MemoLanding";
import landing from "../memo-viewer/memo-landing.module.css";
import {
  centralQuestion,
  heroChart,
  memoKeyFigures,
  type MemoFiling,
} from "../memo-viewer/memo-landing";
import {
  QuestionList,
  QuestionsNotice,
  trackerSelection,
} from "./QuestionList";
import saved from "./saved-memo.module.css";
import { CitedCounts, GapsToWatch, citedCounts } from "./SavedMemoSummary";

function citedFilings(index: CitationIndex) {
  const filings = new Map<string, MemoFiling>();
  for (const evidence of index.values()) {
    if (evidence.kind !== "passage") continue;
    const { form_type, reporting_period, source_url } = evidence.source;
    const url = sourceUrl(source_url);
    if (!url || typeof form_type !== "string" || filings.has(url)) continue;
    const period =
      typeof reporting_period === "string" ? reporting_period : undefined;
    filings.set(url, { form: form_type, url, period, date: period });
  }
  return [...filings.values()].sort((a, b) =>
    (b.period ?? "").localeCompare(a.period ?? ""),
  );
}

interface Publication {
  ticker: string;
  company: string;
  sourceLabel: string;
  sections: SectionNames;
  filings: readonly MemoFiling[];
  questions: typeof researchApi.questions;
  passage: typeof readQuestionPassage;
}

export function JobResults({
  memo,
  completed,
  publication,
  status,
  backLink,
  loadingNotice,
}: {
  memo?: SavedMemo;
  loadingNotice?: React.ReactNode;
  completed: boolean;
  publication?: Publication;
  /** A saved job's status, shown in its hero until the job completes. */
  status?: React.ReactNode;
  /** Link back to the research history, beside a saved job's hero actions. */
  backLink?: React.ReactNode;
}) {
  const { expire } = useSession();
  const { hash, state } = useLocation();
  const [tab, encodedTarget = ""] = hash.slice(1).split("/");
  let target = encodedTarget;
  try {
    target = decodeURIComponent(encodedTarget);
  } catch {
    /* Unknown fragment. */
  }
  const showQuestions = completed && tab === "questions";
  // Both memo pages show saved question coverage beside the article.
  const wantQuestions = completed;
  const [questions, setQuestions] = useState<SavedQuestion[]>();
  const [failure, setFailure] = useState<string>();
  const [revision, setRevision] = useState(0);
  const jobId = memo?.research_job_id;
  const loadQuestions = publication?.questions ?? researchApi.questions;
  useEffect(() => {
    if (!jobId || !wantQuestions || questions !== undefined) return;
    const abort = new AbortController();
    setFailure(undefined);
    void loadQuestions(jobId, abort.signal)
      .then((items) => {
        if (!abort.signal.aborted) setQuestions(items);
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else setFailure(errorMessage(error));
      });
    return () => abort.abort();
  }, [jobId, wantQuestions, questions, revision, expire, loadQuestions]);

  const index = useMemo(
    () =>
      memo ? memoEvidence(memo, publication ? "public" : "memo") : new Map(),
    [memo, publication],
  );
  const charts = useMemo(
    () => memoCharts(memo?.charts, index),
    [memo?.charts, index],
  );
  const ticker = memo?.ticker ?? publication?.ticker ?? "";
  const outline = useMemo(
    () => memoOutline(memo?.research_memo ?? "", ticker, publication?.sections),
    [memo?.research_memo, ticker, publication],
  );
  const filings = useMemo(
    () => publication?.filings ?? citedFilings(index),
    [index, publication],
  );
  const keyFigures = useMemo(() => memoKeyFigures(index), [index]);
  const title = publication?.company ?? outline.company ?? ticker;
  const latestFiling = filings.find((f) => f.period);

  const count = questions?.length;
  const answered = questions?.filter((q) => q.status === "answered").length;
  const dateLabel = memo
    ? new Date(memo.completed_at).toLocaleDateString("en-GB", {
        day: "numeric",
        month: "short",
        year: "numeric",
      })
    : undefined;
  const ready = Boolean(memo) && (!showQuestions || questions !== undefined);
  // A tracker square shows its answer beside the tracker, so the page stays put.
  const fromTracker = state?.source === trackerSelection;
  useEffect(() => {
    if (!target || !ready || fromTracker) return;
    const frame = requestAnimationFrame(() =>
      document
        .getElementById(`${tab}/${target}`)
        ?.scrollIntoView({ block: "start" }),
    );
    return () => cancelAnimationFrame(frame);
  }, [tab, target, ready, fromTracker]);
  const links: SectionNames = [
    ...(publication?.sections ??
      outline.sections.map((s) => [s.id, s.label] as const)),
    ["assumptions", "Assumptions"],
    ["backlog", "Research backlog"],
  ];
  const sectionTab = showQuestions ? "questions" : "memo";
  const tabs = completed && (
    <nav
      className={`public-tabs ${publication ? landing.narrowTabs : ""}`}
      aria-label="Research results"
      onKeyDown={(event) => {
        const links = Array.from(event.currentTarget.querySelectorAll("a"));
        const at = links.indexOf(event.target as HTMLAnchorElement);
        const next = {
          Home: links[0],
          End: links[links.length - 1],
          ArrowRight: links[(at + 1) % links.length],
          ArrowLeft: links[(at - 1 + links.length) % links.length],
        }[event.key];
        if (!next) return;
        event.preventDefault();
        next.focus();
        next.click();
      }}
    >
      <a href="#memo" aria-current={!showQuestions ? "page" : undefined}>
        Memo
      </a>
      <a href="#questions" aria-current={showQuestions ? "page" : undefined}>
        Questions {count !== undefined && <small>{count}</small>}
      </a>
      <a className={saved.sectionTab} href="#memo/assumptions">
        Assumptions
      </a>
      <a className={saved.sectionTab} href="#memo/backlog">
        Research backlog
      </a>
    </nav>
  );
  const questionsView = !memo ? (
    <QuestionsNotice>{loadingNotice}</QuestionsNotice>
  ) : questions !== undefined ? (
    <QuestionList
      job={memo.research_job_id}
      questions={questions}
      target={target}
      previousCategory={
        typeof state?.category === "string" ? state.category : ""
      }
      readPassage={publication?.passage ?? readQuestionPassage}
      published={Boolean(publication)}
    />
  ) : failure ? (
    <QuestionsNotice>
      <Feedback kind="error">
        {failure}{" "}
        <button
          className="inline-button"
          onClick={() => setRevision((n) => n + 1)}
        >
          Retry questions
        </button>
      </Feedback>
    </QuestionsNotice>
  ) : (
    <QuestionsNotice>
      <p role="status">Loading questions…</p>
    </QuestionsNotice>
  );
  const workspace = (children: React.ReactNode) => (
    <EvidenceWorkspace
      key={`${memo?.memo_id}/${sectionTab}`}
      readingTarget={hash}
      index={index}
      charts={charts}
      assessmentLinks={completed}
    >
      {children}
    </EvidenceWorkspace>
  );
  const coverageNotice = failure ? (
    <Feedback kind="error">
      {failure}{" "}
      <button
        className="inline-button"
        onClick={() => setRevision((n) => n + 1)}
      >
        Retry questions
      </button>
    </Feedback>
  ) : (
    <p role="status">Loading questions…</p>
  );
  const cited = useMemo(() => citedCounts(index, charts), [index, charts]);
  const reading = showQuestions ? (
    workspace(questionsView)
  ) : (
    <div className={`public-reading ${landing.reading}`}>
      <MemoRail
        links={links}
        current={target || "overview"}
        filings={filings}
        sourceLabel={publication?.sourceLabel ?? ticker}
      />
      <div className="desk-content">
        {workspace(
          memo ? (
            <MemoViewer
              memo={memo}
              outline={outline}
              published={Boolean(publication)}
            />
          ) : (
            loadingNotice
          ),
        )}
      </div>
      {publication ? (
        <CoverageColumn questions={questions} notice={coverageNotice} />
      ) : (
        (completed || cited.length > 0) && (
          <CoverageColumn label="Memo summary">
            <CitedCounts rows={cited} />
            {completed && (
              <GapsToWatch questions={questions} notice={coverageNotice} />
            )}
          </CoverageColumn>
        )
      )}
    </div>
  );
  // The public example names its tabs in the site header, so it repeats them
  // under the key figures on phones only, where the header has no room for
  // them. Its Questions tab opens with its own hero.
  if (publication)
    return (
      <>
        {showQuestions ? (
          <HeroBand
            kicker={
              count === undefined
                ? title
                : `${title} · ${count} research questions`
            }
            title="Every question put to the filings, graded."
            lede="Each answer carries its status, the passages behind it, and what is still missing."
            aside={<CoverageLegend />}
            asideAlign="end"
          />
        ) : (
          memo && (
            <MemoHero
              kicker={`Public research example · ${title} · ${ticker}`}
              headline={outline.headline || title}
              lede={centralQuestion(memo.research_memo)}
              filings={filings}
              questionCount={count}
              chart={heroChart(charts)}
            />
          )
        )}
        <div className="desk-width">
          {!showQuestions && keyFigures.length > 0 && (
            <KeyFigures figures={keyFigures} label="Key figures" />
          )}
          {tabs}
          {reading}
        </div>
      </>
    );
  // A saved job opens on the same hero, under its own ticker and date.
  const facts: React.ReactNode[] = [
    ticker,
    latestFiling?.period && `Latest cited period ${latestFiling.period}`,
    count ? `${answered} of ${count} questions answered in full` : undefined,
    !completed && status,
  ].filter(Boolean);
  return (
    <>
      {memo && (
        <MemoHero
          kicker={`Saved research · ${completed ? "completed" : "saved"} ${dateLabel}`}
          headline={
            outline.company && outline.headline
              ? `${outline.company}: ${outline.headline}`
              : outline.headline || title
          }
          lede={centralQuestion(memo.research_memo)}
          filings={filings}
          chart={heroChart(charts)}
          meta={facts.map((fact, index) => (
            <Fragment key={index}>
              {index > 0 && " · "}
              {fact}
            </Fragment>
          ))}
          actions={
            <>
              {completed && (
                <a className="button button--secondary" href="#questions">
                  Open the question tracker
                </a>
              )}
              {backLink}
            </>
          }
        />
      )}
      <div className="desk-width">
        {tabs}
        {!showQuestions && keyFigures.length > 0 && (
          <KeyFigures figures={keyFigures} label="Key figures" />
        )}
        {reading}
      </div>
    </>
  );
}
