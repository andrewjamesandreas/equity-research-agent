import type { Root } from "mdast";
import { fromMarkdown } from "mdast-util-from-markdown";
import { toString } from "mdast-util-to-string";

export type SectionNames = readonly (readonly [string, string])[];

export function memoOutline(
  markdown: string,
  ticker: string,
  names?: SectionNames,
) {
  const headings = fromMarkdown(markdown).children.filter(
    (node) => node.type === "heading" && node.depth <= 2,
  );
  const title = headings[0];
  const titleText =
    title?.type === "heading" && title.depth === 1 ? toString(title) : "";
  const cover = titleText.match(/^(.+?)(?:\s+[|—–-]\s+|:\s+)(?=\S)/);
  // Historical headings can start with the thesis. Only promote an identifiable issuer.
  const candidate = cover?.[1] ?? titleText;
  const company =
    candidate &&
    (candidate === ticker ||
      /\b(?:inc|corporation|corp|limited|ltd|plc|company)\.?$/i.test(candidate))
      ? candidate
      : undefined;
  const sections = headings.map((heading, index) => ({
    line: heading.position?.start.line,
    id:
      names?.[index]?.[0] ??
      (index === 0 ? "overview" : `section-${index + 1}`),
    label:
      names?.[index]?.[1] ??
      (heading.type === "heading" && heading.depth === 1 && index === 0
        ? "Investment view"
        : toString(heading)),
  }));
  const titlePrefix = company ? cover?.[0] : undefined;
  // The memo's own headline, without the issuer prefix the cover already shows.
  const headline = titleText.slice(titlePrefix?.length ?? 0).trim();
  return { company, titlePrefix, headline, sections };
}

export type MemoOutline = ReturnType<typeof memoOutline>;

// Decorate the parsed headings so code samples and references keep their Markdown semantics.
export function reportHeadings(options: {
  outline: MemoOutline;
  collapseProfile: boolean;
}) {
  return (tree: Root) => {
    for (const node of tree.children) {
      if (node.type !== "heading" || node.depth > 2) continue;
      const section = options.outline.sections.find(
        (item) => item.line === node.position?.start.line,
      );
      if (!section) continue;
      node.data = { ...node.data, hProperties: { id: `memo/${section.id}` } };
      if (node.depth === 1) node.depth = 2;
      const first = node.children[0];
      const prefix = options.outline.titlePrefix;
      if (
        section === options.outline.sections[0] &&
        prefix &&
        first?.type === "text" &&
        first.value.startsWith(prefix)
      ) {
        first.value = first.value.slice(prefix.length);
      }
    }
    // Only the curated Apple publication identifies its second block as a company profile.
    const profile = tree.children[1];
    if (options.collapseProfile && profile?.type === "paragraph") {
      tree.children.splice(1, 1);
      const nextHeading = tree.children.findIndex(
        (node, i) => i > 0 && node.type === "heading",
      );
      tree.children.splice(
        nextHeading < 0 ? tree.children.length : nextHeading,
        0,
        {
          type: "blockquote",
          data: {
            hName: "details",
            hProperties: { className: ["company-profile"] },
          },
          children: [
            {
              type: "paragraph",
              data: { hName: "summary" },
              children: [{ type: "text", value: "Company profile" }],
            },
            profile,
          ],
        },
      );
    }
  };
}
