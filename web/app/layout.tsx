import type { Metadata } from "next";
import { connection } from "next/server";
import "./globals.css";
import { PRODUCT } from "@/lib/brand";
import { Providers } from "./providers";

// Nonce-based CSP (proxy.ts) needs every HTML response rendered per request: a prerendered static shell
// (Cache Components / PPR) would be built without the request's nonce and its scripts would be blocked.
// So the root layout waits for the request (connection()) and is allowed to block (instant = false):
// no static shell, the whole document streams per request with Next stamping the nonce on its scripts.
// Trade-off: no prerendered HTML/CDN caching of pages (they are all auth-gated client apps or the small
// public site, so the cost is one cheap server render per document request). "use cache" data and
// client-side navigations (RSC payloads) are unaffected.
export const instant = false;

export const metadata: Metadata = {
  title: { default: `${PRODUCT}: open-source AI answers your team can cite`, template: `%s · ${PRODUCT}` },
  description:
    `${PRODUCT} is the open-source AI search and research engine for your company's knowledge. Permission-aware, and every claim comes with a footnote. Self-host it or use ${PRODUCT} Cloud.`,
};

export default async function RootLayout({ children }: LayoutProps<"/">) {
  await connection();
  return (
    <html lang="en" className="h-full antialiased">
      <body className="flex min-h-full flex-col">
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
