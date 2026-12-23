// The path prefix the app is published under ("/agentsearch"), or "" at the root of its origin.
// Set at build time with AS_WEB_BASE_PATH (next.config.ts inlines it as NEXT_PUBLIC_BASE_PATH); it must equal the
// path of the backend's AS_PUBLIC_URL. next/link, the router and Next's own assets add the prefix themselves;
// everything else (fetch, window.location, plain <a href>) goes through withBase() or API_URL.

/** "" | "/" | "agentsearch/" | "/agentsearch" -> "" or "/agentsearch"; throws on anything that is not a plain path. */
export function normaliseBasePath(raw: string | null | undefined): string {
  const p = (raw ?? "").trim().replace(/^\/+|\/+$/g, "");
  if (!p) return "";
  if (!/^[\w~-][\w.~-]*(\/[\w~-][\w.~-]*)*$/.test(p)) throw new Error(`AS_WEB_BASE_PATH is not a plain path: ${raw}`);
  return `/${p}`;
}

/** Where API calls go: `<result>/v1/...`. A relative (same-origin) API lives under the same prefix as the pages. */
export function resolveApiUrl(raw: string | null | undefined, base: string): string {
  const url = (raw ?? "http://localhost:8180").replace(/\/$/, "");
  return /^https?:\/\//.test(url) ? url : base + url;
}

export const BASE_PATH = normaliseBasePath(process.env.NEXT_PUBLIC_BASE_PATH);
export const API_URL = resolveApiUrl(process.env.NEXT_PUBLIC_API_URL, BASE_PATH);

/** Prefix a root-relative path ("/docs"); "#anchor", "//host" and absolute URLs are returned unchanged. */
export function withBase(href: string, base: string = BASE_PATH): string {
  return href.startsWith("/") && !href.startsWith("//") ? base + href : href;
}

/** The app path of a path that may carry the prefix: "/agentsearch/chat" -> "/chat". */
export function stripBase(path: string, base: string = BASE_PATH): string {
  if (!base || !path.startsWith(base)) return path;
  const rest = path.slice(base.length);
  if (rest === "") return "/";
  return rest.startsWith("/") ? rest : /^[?#]/.test(rest) ? `/${rest}` : path;
}
