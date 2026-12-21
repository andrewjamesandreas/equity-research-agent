import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import type { SavedQuestion } from "../../api/research";
import { ApiError, errorMessage } from "../../api/client";
import { useSession } from "../auth/SessionProvider";
import { citationKey, type readQuestionPassage } from "../../api/evidence";
import { MemoMarkdown } from "../memo-viewer/MemoMarkdown";
import { Panel } from "../../components/Panel";
import { QuestionTracker } from "../../components/QuestionTracker";
import { StatusMarker } from "../../components/StatusMarker";
import {
  answerSummary,
  categoryLabel,
  citedPassageIds,
  coverageLabels,
  coverageTones,
} from "../../components/question-coverage";
import { useCitations } from "../memo-viewer/CitationWorkspace";
import styles from "./questions.module.css";

/** Location state set when a tracker square selects a question. */
export const trackerSelection = "tracker";

type Origin = "panel" | "list";

// Opens one of a question's saved passages in the evidence panel. Published
// passages cited by the memo come from its index; others are read on demand.
function usePassageOpener(
  job: string,
  readPassage: typeof readQuestionPassage,
  published: boolean,
  target: string,
) {
  const citations = useCitations();
  const { expire } = useSession();
  const request = useRef<AbortController | null>(null);
  const [state, setState] = useState<{
    origin: Origin;
    opening: boolean;
    error: string;
  }>();
  useEffect(() => {
    setState(undefined);
    return () => request.current?.abort();
  }, [target]);
  const open = useCallback(
    async (
      q: SavedQuestion,
      id: string,
      number: number,
      button: HTMLButtonElement,
      origin: Origin,
    ) => {
      request.current?.abort();
      const abort = new AbortController();
      request.current = abort;
      setState({ origin, opening: true, error: "" });
      try {
        const existing = citations?.index.get(citationKey("passage", id));
        const evidence =
          published &&
          existing?.kind === "passage" &&
          existing.provenance.assessment_id === q.assessmentId
            ? existing
            : await readPassage(job, q.assessmentId, id, number, abort.signal);
        if (!abort.signal.aborted && button.isConnected)
          citations?.open(evidence, button);
        if (!abort.signal.aborted) setState(undefined);
      } catch (error) {
        if (abort.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else
          setState({
            origin,
            opening: false,
            error: published
              ? "The filing excerpt could not be opened. Select its citation to try again."
              : errorMessage(error),
          });
      }
    },
    [citations, expire, job, published, readPassage],
  );
  const feedback = (origin: Origin) =>
    state?.origin === origin && (
      <>
        {state.opening && <p role="status">Opening filing evidence…</p>}
        {state.error && <p role="alert">{state.error}</p>}
      </>
    );
  return { open, feedback, selected: citations?.selected };
}

/**
 * The **Questions** tab: coverage tracker beside the selected answer, then
 * category navigation and the searchable list of saved assessments.
 */
export function QuestionList({
  questions,
  target,
  previousCategory,
  job,
  readPassage,
  published,
}: {
  questions: SavedQuestion[];
  /** Fragment after `#questions/`: an assessment ID or `group-<category>`. */
  target: string;
  previousCategory: string;
  job: string;
  readPassage: typeof readQuestionPassage;
  published: boolean;
}) {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const passages = usePassageOpener(job, readPassage, published, target);
  const category = target.startsWith("group-")
    ? target.slice(6)
    : previousCategory;
  const selected = questions.find((q) => q.assessmentId === target);
  const shown = selected ?? questions[0];
  const categories = [...new Set(questions.map((q) => q.category))];
  const numbered = questions.map((q, i) => ({ q, number: i + 1 }));
  const filtered = numbered.filter(
    ({ q }) =>
      q === selected ||
      ((!category || q.category === category) &&
        q.text.toLowerCase().includes(query.trim().toLowerCase())),
  );
  const categoryHash = category
    ? `questions/group-${encodeURIComponent(category)}`
    : "questions";

  return (
    <div className={styles.view}>
      {shown && (
        <section className={styles.coverage} aria-label="Coverage">
          <QuestionTracker
            questions={questions}
            selectedId={shown.assessmentId}
            onSelect={(q) =>
              void navigate(
                { hash: `questions/${q.assessmentId}` },
                { state: { category, source: trackerSelection } },
              )
            }
          />
          <AnswerPanel
            q={shown}
            number={questions.indexOf(shown) + 1}
            questions={questions}
            selectedPassage={passages.selected?.id}
            open={(id, button) =>
              void passages.open(shown, id, 1, button, "panel")
            }
            feedback={passages.feedback("panel")}
          />
        </section>
      )}
      <div className={styles.browse}>
        <nav className={styles.categories} aria-label="Assessment categories">
          <p className={styles.categoriesLabel}>Categories</p>
          {[
            ["", "All questions"] as const,
            ...categories.map((c) => [c, categoryLabel(c)] as const),
          ].map(([key, label]) => (
            <a
              key={key}
              href={
                key
                  ? `#questions/group-${encodeURIComponent(key)}`
                  : "#questions"
              }
              aria-current={key === category ? "location" : undefined}
            >
              {label}
            </a>
          ))}
        </nav>
        <div className={styles.results}>
          <div className={styles.tools}>
            <input
              type="search"
              className={styles.search}
              aria-label="Find a question"
              placeholder="Find a question"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <span className={styles.count}>
              {filtered.length} of {questions.length}
            </span>
          </div>
          {filtered.length === 0 && (
            <p role="status" className={styles.empty}>
              {questions.length
                ? "No matching questions."
                : "No question assessments were saved for this job."}
            </p>
          )}
          <ol
            className={`public-question-list ${styles.list}`}
            aria-label="Saved question assessments"
          >
            {filtered.map(({ q, number }) => {
              const expanded = q === selected;
              const ids = citedPassageIds(q);
              return (
                <li
                  key={q.assessmentId}
                  id={`questions/${q.assessmentId}`}
                  className={styles.item}
                >
                  <h3 className={styles.rowHeading}>
                    <button
                      type="button"
                      className={styles.toggle}
                      aria-expanded={expanded}
                      aria-controls={`answer-${q.assessmentId}`}
                      onClick={() =>
                        void navigate(
                          {
                            hash: expanded
                              ? categoryHash
                              : `questions/${q.assessmentId}`,
                          },
                          { state: { category } },
                        )
                      }
                    >
                      <span className={styles.number}>{number}</span>
                      <span className={styles.status}>
                        <StatusMarker tone={coverageTones[q.status]}>
                          {coverageLabels[q.status]}
                        </StatusMarker>
                      </span>
                      <strong className={styles.question}>{q.text}</strong>
                      <span className={styles.glyph} aria-hidden="true">
                        {expanded ? "−" : "+"}
                      </span>
                    </button>
                  </h3>
                  {!expanded && (
                    <p className={styles.preview}>{answerSummary(q, 260)}</p>
                  )}
                  <div
                    id={`answer-${q.assessmentId}`}
                    className={`public-answer ${styles.answer}`}
                    hidden={!expanded}
                  >
                    {expanded && (
                      <>
                        <MemoMarkdown>
                          {q.answer ??
                            "The selected evidence did not support an answer."}
                        </MemoMarkdown>
                        <QuestionDetails
                          q={q}
                          references={(refs) =>
                            refs.map((id) => (
                              <button
                                key={id}
                                className="citation-button"
                                aria-expanded={passages.selected?.id === id}
                                aria-label={`Question ${number}, SEC citation ${ids.indexOf(id) + 1}`}
                                onClick={(e) =>
                                  void passages.open(
                                    q,
                                    id,
                                    ids.indexOf(id) + 1,
                                    e.currentTarget,
                                    "list",
                                  )
                                }
                              >
                                SEC {ids.indexOf(id) + 1}
                              </button>
                            ))
                          }
                        />
                        {passages.feedback("list")}
                      </>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>
        </div>
      </div>
    </div>
  );
}

/** Loading or failure message in the place of the questions view. */
export function QuestionsNotice({ children }: { children: ReactNode }) {
  return <div className={styles.view}>{children}</div>;
}

function AnswerPanel({
  q,
  number,
  questions,
  selectedPassage,
  open,
  feedback,
}: {
  q: SavedQuestion;
  number: number;
  questions: SavedQuestion[];
  selectedPassage?: string;
  open: (id: string, button: HTMLButtonElement) => void;
  feedback: ReactNode;
}) {
  const peers = questions.filter((item) => item.category === q.category);
  const ids = citedPassageIds(q);
  return (
    <Panel
      className={styles.panel}
      label={`${categoryLabel(q.category)} · question ${peers.indexOf(q) + 1} of ${peers.length}`}
    >
      <h3 className={styles.panelQuestion}>{q.text}</h3>
      <p className={styles.panelStatus}>
        <StatusMarker tone={coverageTones[q.status]}>
          {coverageLabels[q.status]}
        </StatusMarker>
      </p>
      <p className={styles.panelSummary}>{answerSummary(q, 420)}</p>
      <div className={styles.panelFoot}>
        <span>
          {ids.length === 0
            ? "No cited passages"
            : `${ids.length} cited ${ids.length === 1 ? "passage" : "passages"}`}
        </span>
        {ids.length > 0 && (
          <button
            type="button"
            className={styles.evidence}
            aria-expanded={selectedPassage === ids[0]}
            aria-label={`Open evidence for question ${number}`}
            onClick={(e) => open(ids[0], e.currentTarget)}
          >
            Open evidence
          </button>
        )}
      </div>
      {feedback}
    </Panel>
  );
}

function QuestionDetails({
  q,
  references,
}: {
  q: SavedQuestion;
  references: (ids: string[]) => ReactNode;
}) {
  return (
    <>
      {q.findings.length > 0 && (
        <>
          <h3>Findings</h3>
          <ul>
            {q.findings.map((f, i) => (
              <li key={i}>
                {f.statement} {references(f.passageIds)}
              </li>
            ))}
          </ul>
        </>
      )}
      {q.missing.length > 0 && (
        <>
          <h3>Missing information</h3>
          <ul>
            {q.missing.map((item, i) => (
              <li key={i}>{item}</li>
            ))}
          </ul>
        </>
      )}
      {q.conflicts.map((c, i) => (
        <div key={i}>
          <h3>{c.resolved ? "Resolved conflict" : "Unresolved conflict"}</h3>
          <p>
            {c.description} {references(c.passageIds)}
          </p>
          <p>{c.explanation}</p>
        </div>
      ))}
      <details>
        <summary>Assessment details</summary>
        <p>{q.rationale}</p>
        {q.limitations.length > 0 && (
          <>
            <h3>Limitations</h3>
            <ul>
              {q.limitations.map((item, i) => (
                <li key={i}>{item}</li>
              ))}
            </ul>
          </>
        )}
      </details>
    </>
  );
}
