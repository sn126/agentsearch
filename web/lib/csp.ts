// Content Security Policy and the other security response headers for web pages.
// Pure functions so tests (and the backend lane) can assert the exact policy; proxy.ts applies them.

export type CspOptions = {
  /** Per-request nonce (base64). Next.js reads it back from the request's CSP header and stamps its scripts. */
  nonce: string;
  /** Origin of the API when it differs from the web origin (dev: http://localhost:8180); "" or null when same-origin. */
  apiOrigin?: string | null;
  /** NODE_ENV === "development": React needs eval for dev tooling (error stacks, refresh). Never true in production. */
  dev?: boolean;
};

/** The origin (scheme://host:port) of an absolute URL, or null for "" / relative / malformed values. */
export function originOf(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "http:" || u.protocol === "https:" ? u.origin : null;
  } catch {
    return null;
  }
}

/**
 * Build the Content-Security-Policy header value.
 *
 * Scripts: nonce + 'strict-dynamic' (scripts Next loads from a nonced script are trusted; no host allowlist,
 * no 'unsafe-inline'). 'unsafe-eval' only in development.
 * Styles: nonce in production. Next.js stamps the nonce on the <style>/<link> tags it emits; React style
 * *attributes* (style={{...}}) are not affected by style-src-elem nonces, but are by style-src: browsers
 * treat style attributes under 'style-src-attr'. We keep inline style attributes allowed through
 * style-src-attr 'unsafe-inline' (styles only, never scripts): the app sets widths/colours via style={{}},
 * which can't carry a nonce, and a style attribute cannot execute script. Development additionally allows
 * inline <style> because the dev server injects CSS without a nonce for HMR.
 */
export function buildCsp({ nonce, apiOrigin, dev = false }: CspOptions): string {
  const api = originOf(apiOrigin ?? null);
  const n = `'nonce-${nonce}'`;
  const directives: [string, string[]][] = [
    ["default-src", ["'self'"]],
    ["script-src", ["'self'", n, "'strict-dynamic'", ...(dev ? ["'unsafe-eval'"] : [])]],
    ["style-src", dev ? ["'self'", "'unsafe-inline'"] : ["'self'", n]],
    ["style-src-attr", ["'unsafe-inline'"]],
    ["img-src", ["'self'", "data:", "blob:"]],
    ["font-src", ["'self'"]],
    // Dev: the HMR websocket is same-origin (ws: is covered by 'self' in CSP3 browsers).
    ["connect-src", ["'self'", ...(api ? [api] : [])]],
    ["frame-ancestors", ["'none'"]],
    ["base-uri", ["'self'"]],
    // SSO / Google sign-in start is a form-less navigation, but the OIDC start may be a form POST: allow the API.
    ["form-action", ["'self'", ...(api ? [api] : [])]],
    ["object-src", ["'none'"]],
  ];
  return directives.map(([k, v]) => `${k} ${v.join(" ")}`).join("; ");
}

/**
 * Static security headers for every web response (CSP is per request, see buildCsp). `sharedHost`: the app is
 * published under a path of someone else's host, so HSTS must not speak for that host's subdomains.
 */
export function securityHeaders({ https, sharedHost = false }: { https: boolean; sharedHost?: boolean }): Record<string, string> {
  return {
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    ...(https ? { "Strict-Transport-Security": sharedHost ? "max-age=63072000" : "max-age=63072000; includeSubDomains" } : {}),
  };
}

/** A fresh base64 nonce (128 bits from the Web Crypto RNG; works in the Node and edge runtimes). */
export function newNonce(): string {
  const b = new Uint8Array(16);
  crypto.getRandomValues(b);
  let s = "";
  for (const x of b) s += String.fromCharCode(x);
  return btoa(s);
}
