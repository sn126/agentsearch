import { NextResponse, type NextRequest } from "next/server";
import { BASE_PATH } from "./lib/basePath";
import { buildCsp, newNonce, securityHeaders } from "./lib/csp";

/**
 * Per-request CSP nonce + security headers for every page.
 *
 * The nonce goes into the *request* Content-Security-Policy header: Next.js parses it during render and
 * stamps the nonce on its framework/page scripts and inline flight-data scripts (docs: guides/
 * content-security-policy). That only works for HTML rendered at request time, so the root layout awaits
 * connection() (see app/layout.tsx), which makes every page dynamic: no prerendered static shell (PPR),
 * which would carry build-time scripts without the nonce. Trade-off: pages are server-rendered per
 * request instead of served from the prerendered shell. Client navigations still use the RSC payload
 * (no HTML, no new nonce needed: scripts loaded by a nonced script are trusted via 'strict-dynamic').
 */
export function proxy(request: NextRequest) {
  const nonce = newNonce();
  const csp = buildCsp({
    nonce,
    apiOrigin: process.env.NEXT_PUBLIC_API_URL,
    dev: process.env.NODE_ENV === "development",
  });
  const https =
    request.nextUrl.protocol === "https:" ||
    request.headers.get("x-forwarded-proto") === "https" ||
    process.env.AS_WEB_HSTS === "1";

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", csp);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  for (const [k, v] of Object.entries(securityHeaders({ https, sharedHost: BASE_PATH !== "" }))) response.headers.set(k, v);
  return response;
}

export const config = {
  matcher: [
    // Under a basePath the pattern below does not match the base path itself (the project page).
    "/",
    // Every page; not static assets (immutable, no HTML) or the favicon.
    "/((?!_next/static|_next/image|favicon.ico).*)",
  ],
};
