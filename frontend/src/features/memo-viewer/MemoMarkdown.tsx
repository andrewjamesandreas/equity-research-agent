import type { ComponentProps } from "react";
import ReactMarkdown, { defaultUrlTransform } from "react-markdown";
import type { Components, ExtraProps } from "react-markdown";
import remarkGfm from "remark-gfm";
import { reportHeadings, type MemoOutline } from "./memo-outline";
import { citationKey } from "../../api/evidence";
import { chartMarkers } from "./chart-markers";
import { SavedChart } from "./SavedChart";
import { citationMarkers } from "./citation-markers";
import { useCitations } from "./CitationWorkspace";
import { citationControlKey } from "./citation-lineage";

// A stable component type preserves each trigger's DOM identity across selection.
function CitationControl({
  node,
  children,
}: ComponentProps<"button"> & ExtraProps) {
  const citations = useCitations();
  const kind = node?.properties["data-citation-kind"];
  const id = node?.properties["data-citation-id"];
  const evidence =
    (kind === "passage" || kind === "financial") && typeof id === "string"
      ? citations?.index.get(citationKey(kind, id))
      : undefined;
  if (!evidence || !citations)
    return <span className="citation-unavailable">{children}</span>;
  const label = `${evidence.kind === "passage" ? "SEC" : "Financial"} citation ${evidence.number}`;
  const expanded =
    citations.selected?.kind === evidence.kind &&
    citations.selected.id === evidence.id;
  return (
    <button
      className="citation-button"
      type="button"
      aria-label={label}
      aria-controls="citation-evidence"
      aria-expanded={expanded}
      {...citationControlKey(evidence.kind, evidence.id)}
      onClick={(event) => citations.open(evidence, event.currentTarget)}
    >
      <span aria-hidden="true">
        {evidence.kind === "passage" ? "SEC" : "FIN"} {evidence.number}
      </span>
    </button>
  );
}
const components: Components = {
  button: CitationControl,
  figure: ({ node }) => <SavedChart id={node?.properties["data-chart-id"]} />,
  a: ({ href, children }) =>
    href ? (
      <a href={href} target="_blank" rel="noopener noreferrer">
        {children}
      </a>
    ) : (
      <span>{children}</span>
    ),
  img: ({ alt }) => (
    <span className="memo-image-note">
      {alt ? `[Image: ${alt}]` : "[Image omitted]"}
    </span>
  ),
  table: ({ children }) => (
    <div className="memo-table-scroll">
      <table>{children}</table>
    </div>
  ),
};

export function MemoMarkdown({
  children,
  charts = false,
  outline,
  collapseProfile = false,
}: {
  children: string;
  charts?: boolean;
  outline?: MemoOutline;
  collapseProfile?: boolean;
}) {
  const plugins: NonNullable<
    ComponentProps<typeof ReactMarkdown>["remarkPlugins"]
  > = [remarkGfm, citationMarkers];
  if (charts) plugins.push(chartMarkers);
  if (outline) plugins.push([reportHeadings, { outline, collapseProfile }]);
  return (
    <ReactMarkdown
      remarkPlugins={plugins}
      skipHtml
      urlTransform={(url) => {
        const safe = defaultUrlTransform(url);
        return /^(https?:|mailto:|#|\/)/i.test(safe) ? safe : "";
      }}
      components={components}
    >
      {children}
    </ReactMarkdown>
  );
}
