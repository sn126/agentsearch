import Link from "next/link";

// Own 404 page: Next's built-in one ships an inline <style> without the CSP nonce (blocked by style-src).
export default function NotFound() {
  return (
    <main className="mx-auto flex w-full max-w-lg flex-1 flex-col justify-center gap-3 px-4 py-16">
      <h1 className="text-lg font-semibold tracking-tight">Page not found</h1>
      <p className="text-sm text-muted">There is nothing at this address.</p>
      <p className="text-sm">
        <Link href="/" className="text-accent underline">
          Go to the home page
        </Link>
      </p>
    </main>
  );
}
