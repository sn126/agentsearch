import { Suspense } from "react";
import { Header } from "@/components/Header";

/** Shell for the product itself (everything except the public site at `/`). */
export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <a href="#main" className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 btn">
        Skip to content
      </a>
      <Suspense fallback={<div className="h-12 border-b border-border" />}>
        <Header />
      </Suspense>
      <main id="main" className="mx-auto w-full max-w-6xl flex-1 px-4 py-6">
        {children}
      </main>
    </>
  );
}
