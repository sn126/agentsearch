"use client";

// One policy for everything rendered from model output or document/connector content (EchoLeak, CVE-2025-32711:
// an image URL carrying private data that the client loads without a click).
//   - nothing in that content may make the browser fetch an external URL by itself: images, media, frames,
//     objects, stylesheets and CSS url() are never emitted as elements, only shown as text
//   - links are inert text with the full destination visible; opening takes an explicit click that shows the
//     full URL again before the anchor exists
//   - only http(s) and mailto are ever clickable; every other scheme, relative and protocol-relative URL is text
//   - raw HTML is never rendered (react-markdown without rehype-raw escapes it as text)
// App-generated links (documentHref, citation chips) do not go through here.

import { useState, type ReactNode } from "react";
import type { Components } from "react-markdown";

/** Characters browsers ignore inside a URL scheme, plus invisible separators. */
function stripInvisible(s: string): string {
  let out = "";
  for (const ch of s) {
    const c = ch.codePointAt(0)!;
    const drop = c <= 0x20 || (c >= 0x7f && c <= 0x9f) || (c >= 0x200b && c <= 0x200f) || c === 0x2028 || c === 0x2029 || c === 0x2060 || c === 0xfeff;
    if (!drop) out += ch;
  }
  return out;
}

/** The normalized URL if it may become clickable (absolute http/https with a host, or mailto), else null. */
export function safeHref(url: unknown): string | null {
  if (typeof url !== "string") return null;
  // Browsers drop tabs, newlines and control characters inside a scheme; do the same before judging it.
  const raw = stripInvisible(url);
  if (!/^(https?:|mailto:)/i.test(raw)) return null;
  try {
    const u = new URL(raw);
    if (u.protocol === "mailto:") return /^mailto:[^\s@/]+@[^\s@/]+$/i.test(raw.split("?")[0]) ? raw : null;
    if ((u.protocol !== "http:" && u.protocol !== "https:") || !u.hostname) return null;
    return u.href;
  } catch {
    return null;
  }
}

/** Elements that would load or run something; never rendered, whatever the markdown says. */
export const DISALLOWED_ELEMENTS = [
  "script", "style", "link", "meta", "base", "iframe", "frame", "frameset", "object", "embed", "applet",
  "video", "audio", "source", "track", "picture", "svg", "math", "form", "input", "textarea", "select",
];

/** Keep URLs untouched so the components below can show them as text; no element is given a `src`. */
export const urlTransform = (url: string): string => url;

function plainText(node: ReactNode): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(plainText).join("");
  if (typeof node === "object" && "props" in node) return plainText((node.props as { children?: ReactNode }).children);
  return "";
}

/**
 * A link that leaves the app. Shows the full destination as text; the anchor exists only after a click on
 * "Open link" and a second, explicit confirmation that repeats the full URL. Unsafe URLs are plain text.
 */
export function SafeExternalLink({
  href,
  children,
  className = "text-accent underline underline-offset-2",
  showUrl = true,
}: {
  href: unknown;
  children?: ReactNode;
  className?: string;
  showUrl?: boolean;
}) {
  const [armed, setArmed] = useState(false);
  const safe = safeHref(href);
  const shown = typeof href === "string" ? href : "";
  const label = plainText(children).trim();
  if (!safe) {
    return (
      <span data-safe-link="inert">
        {children}
        {shown && label !== shown && <span className="break-all text-muted"> ({shown})</span>}
      </span>
    );
  }
  const same = label === safe || label === shown;
  return (
    <span data-safe-link="external">
      {children}
      {showUrl && !same && <span className="break-all text-muted"> ({safe})</span>}{" "}
      {armed ? (
        <span className="rounded border border-border bg-surface px-1.5 py-0.5 text-xs">
          Open <span className="break-all font-mono">{safe}</span> in a new tab?{" "}
          <a href={safe} target="_blank" rel="noopener noreferrer nofollow" className={className} onClick={() => setArmed(false)}>
            Open
          </a>{" "}
          <button type="button" className="text-muted underline" onClick={() => setArmed(false)}>
            Cancel
          </button>
        </span>
      ) : (
        <button type="button" className={`${className} text-xs`} onClick={() => setArmed(true)} aria-label={`Open link ${safe}`}>
          Open link…
        </button>
      )}
    </span>
  );
}

/** Inert stand-in for any image: alt text and the full URL as text, nothing is fetched. */
export function ImagePlaceholder({ alt, src }: { alt?: unknown; src?: unknown }) {
  const a = typeof alt === "string" && alt ? alt : "";
  const s = typeof src === "string" ? src : "";
  return (
    <span data-safe-image="blocked" className="break-all text-muted">
      {`[image${a ? `: ${a}` : ""}${s ? ` — ${s}` : ""}]`}
    </span>
  );
}

/** react-markdown `components`: every model-supplied link and image goes through the policy above. */
export const safeMarkdownComponents: Components = {
  a: ({ href, children }) => <SafeExternalLink href={href}>{children}</SafeExternalLink>,
  img: ({ alt, src }) => <ImagePlaceholder alt={alt} src={typeof src === "string" ? src : undefined} />,
};

/** Props to spread on <Markdown>; pass `components={{ ...safeMarkdownComponents, ...mine }}` as well. */
export const safeMarkdownProps = {
  urlTransform,
  disallowedElements: DISALLOWED_ELEMENTS,
};
