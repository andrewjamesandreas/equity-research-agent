import type { Root, RootContent } from "mdast";
import type { VFile } from "vfile";
import { chartId } from "../../api/charts";

// Only a literal, top-level paragraph on its own line can position a figure.
// Markdown links, fenced or inline code, inline HTML and indented text stay inert.
export function chartMarkers() {
  return (tree: Root, file: VFile) => {
    const source = file.toString();
    const markers = new Map<RootContent, string>();
    const seen = new Set<string>();
    const duplicate = new Set<string>();
    for (const child of tree.children) {
      if (
        child.type !== "paragraph" ||
        child.children.length !== 1 ||
        child.children[0].type !== "text" ||
        !child.position
      )
        continue;
      const { start, end } = child.position;
      if (start.column !== 1 || start.line !== end.line) continue;
      const match = /^\[\[chart:([^\r\n]*)\]\]$/.exec(
        source.slice(start.offset, end.offset),
      );
      if (!match) continue;
      const id = match[1];
      markers.set(child, id);
      if (seen.has(id)) duplicate.add(id);
      seen.add(id);
    }
    tree.children = tree.children.flatMap((child): RootContent[] => {
      const id = markers.get(child);
      if (id === undefined) return [child];
      if (duplicate.has(id) || !chartId.test(id) || id.length > 64) return [];
      return [
        {
          type: "paragraph",
          children: [],
          data: { hName: "figure", hProperties: { "data-chart-id": id } },
        },
      ];
    });
  };
}
