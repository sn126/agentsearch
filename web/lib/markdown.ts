// Markdown helpers for answers: `[S1]` citation markers become `cite` nodes (rendered as chips by
// components/Citations.tsx), and a streaming answer gets its open inline markers closed so partial text does not
// flash raw `**`.

interface MdNode {
  type: string;
  value?: string;
  children?: MdNode[];
  data?: { hName?: string; hProperties?: Record<string, unknown> };
}

const CITE = /\[(S\d+)\]/g;
/** Parents whose text must stay literal. */
const LITERAL = new Set(["code", "inlineCode", "link", "linkReference", "definition"]);

function splitText(value: string): MdNode[] | null {
  const out: MdNode[] = [];
  let last = 0;
  for (const m of value.matchAll(CITE)) {
    const i = m.index ?? 0;
    if (i > last) out.push({ type: "text", value: value.slice(last, i) });
    out.push({ type: "citation", data: { hName: "cite", hProperties: { dataSid: m[1] } }, children: [{ type: "text", value: m[1] }] });
    last = i + m[0].length;
  }
  if (!out.length) return null;
  if (last < value.length) out.push({ type: "text", value: value.slice(last) });
  return out;
}

function walk(node: MdNode): void {
  if (!node.children || LITERAL.has(node.type)) return;
  const next: MdNode[] = [];
  for (const child of node.children) {
    if (child.type === "text" && child.value) next.push(...(splitText(child.value) ?? [child]));
    else {
      walk(child);
      next.push(child);
    }
  }
  node.children = next;
}

/** remark plugin: `[S1]` in text (bold, list items, tables, ...) becomes `<cite data-sid="S1">`. */
export function remarkCitations() {
  return (tree: MdNode) => walk(tree);
}

/**
 * Make a partial (still streaming) answer render stably: drop a half-typed citation marker at the very end,
 * and close an unbalanced `**`, `` ` `` or code fence in the last block. A finished answer is left alone.
 */
export function closeOpenMarkdown(text: string): string {
  let t = text.replace(/\[(S\d*)?$/, "");
  const fences = (t.match(/^\s*```/gm) ?? []).length;
  if (fences % 2 === 1) return `${t}\n\`\`\``;
  const blockStart = t.lastIndexOf("\n\n") + 1;
  const block = t.slice(blockStart).replace(/`[^`\n]*`/g, "");
  if ((block.match(/`/g) ?? []).length % 2 === 1) t += "`";
  const strong = (block.match(/\*\*/g) ?? []).length;
  if (strong % 2 === 1) t = /\*\*\s*$/.test(t) ? t.replace(/\*\*\s*$/, "") : `${t.replace(/\s+$/, "")}**`;
  return t;
}
