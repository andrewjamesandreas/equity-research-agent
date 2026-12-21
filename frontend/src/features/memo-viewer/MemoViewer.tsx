import type { SavedMemo } from "../../api/research";
import { MemoMarkdown } from "./MemoMarkdown";
import type { MemoOutline } from "./memo-outline";
export function MemoViewer({
  memo,
  outline,
  published,
}: {
  memo: SavedMemo;
  outline: MemoOutline;
  published: boolean;
}) {
  return (
    <article
      className="memo-viewer public-memo"
      aria-label={`${memo.ticker} saved Research Memo`}
    >
      <p className="desk-kicker">Investment memo</p>
      <div className="memo-prose">
        <MemoMarkdown
          charts={Array.isArray(memo.charts)}
          outline={outline}
          collapseProfile={published}
        >
          {memo.research_memo}
        </MemoMarkdown>
      </div>
      <MemoSupplements memo={memo} />
    </article>
  );
}
function MemoSupplements({ memo }: { memo: SavedMemo }) {
  return (
    <>
      <section
        className="memo-supplement"
        id="memo/assumptions"
        aria-labelledby="assumptions-heading"
      >
        <span className="eyebrow">The premises behind the view</span>
        <h2 id="assumptions-heading">Assumptions</h2>
        {memo.assumptions.length === 0 ? (
          <p>No additional assumptions were recorded.</p>
        ) : (
          <ol className="assumption-list">
            {memo.assumptions.map((item, index) => (
              <li key={index}>
                <div role="heading" aria-level={3} className="supplement-title">
                  <MemoMarkdown>{item.premise}</MemoMarkdown>
                </div>
                <dl>
                  <dt>Basis</dt>
                  <dd>
                    <MemoMarkdown>{item.basis}</MemoMarkdown>
                  </dd>
                  <dt>Uncertainty</dt>
                  <dd>
                    <MemoMarkdown>{item.uncertainty}</MemoMarkdown>
                  </dd>
                  <dt>Implications</dt>
                  <dd>
                    <MemoMarkdown>{item.implications}</MemoMarkdown>
                  </dd>
                </dl>
              </li>
            ))}
          </ol>
        )}
      </section>
      <section
        className="memo-supplement"
        id="memo/backlog"
        aria-labelledby="backlog-heading"
      >
        <span className="eyebrow">Where to look next</span>
        <h2 id="backlog-heading">Ranked Research Backlog</h2>
        {memo.ranked_research_backlog.length === 0 ? (
          <p>No further research questions were recorded.</p>
        ) : (
          <ol className="backlog-list">
            {memo.ranked_research_backlog.map((item, index) => (
              <li key={index}>
                <div className="backlog-rank" aria-hidden="true">
                  {String(index + 1).padStart(2, "0")}
                </div>
                <div>
                  <div
                    role="heading"
                    aria-level={3}
                    className="supplement-title"
                  >
                    <MemoMarkdown>{item.question}</MemoMarkdown>
                  </div>
                  <p className="backlog-ratings">
                    Impact: {item.impact} <span>·</span> Uncertainty:{" "}
                    {item.uncertainty}
                  </p>
                  <dl>
                    <dt>Why it matters</dt>
                    <dd>
                      <MemoMarkdown>{item.rationale}</MemoMarkdown>
                    </dd>
                    <dt>Evidence needed</dt>
                    <dd>
                      <MemoMarkdown>{item.evidence_needed}</MemoMarkdown>
                    </dd>
                    <dt>Possible implications</dt>
                    <dd>
                      <MemoMarkdown>{item.possible_implications}</MemoMarkdown>
                    </dd>
                  </dl>
                </div>
              </li>
            ))}
          </ol>
        )}
      </section>
    </>
  );
}
