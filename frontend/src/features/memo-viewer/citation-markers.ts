import type { Root, RootContent, Text } from "mdast";

type Branch = { type: string; children: RootContent[] };
const marker =
  /\[\[(passage|financial):([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\]\]/g;

// Transform Markdown text nodes, never HTML strings or markup-bearing contexts.
export function citationMarkers() {
  return (tree: Root) => {
    const walk = (parent: Branch) => {
      if (
        [
          "code",
          "inlineCode",
          "html",
          "link",
          "linkReference",
          "image",
          "imageReference",
          "definition",
        ].includes(parent.type)
      )
        return;
      // Inline raw HTML can have text-node siblings; keep that entire block inert.
      if (
        parent.type !== "root" &&
        parent.children.some((child) => child.type === "html")
      )
        return;
      const result: RootContent[] = [];
      for (const child of parent.children) {
        if (child.type === "text") {
          let cursor = 0;
          for (const match of child.value.matchAll(marker)) {
            const start = match.index;
            if (start > cursor)
              result.push({
                type: "text",
                value: child.value.slice(cursor, start),
              });
            const node: Text = {
              type: "text",
              value: match[0],
              data: {
                hName: "button",
                hProperties: {
                  type: "button",
                  "data-citation-kind": match[1].toLowerCase(),
                  "data-citation-id": match[2].toLowerCase(),
                },
              },
            };
            result.push(node);
            cursor = start + match[0].length;
          }
          if (cursor < child.value.length)
            result.push({ type: "text", value: child.value.slice(cursor) });
        } else {
          if ("children" in child) walk(child);
          result.push(child);
        }
      }
      parent.children = result;
    };
    walk(tree);
  };
}
