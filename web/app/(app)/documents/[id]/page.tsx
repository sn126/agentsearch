"use client";

import { SafeExternalLink } from "@/lib/safeMarkdown";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { ErrorNote, PageTitle, RequireKey } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { excerptFromHash, highlightPieces } from "@/lib/citations";

export default function DocumentPage() {
  return (
    <RequireKey>
      <Document />
    </RequireKey>
  );
}

function Document() {
  const params = useParams<{ id: string }>();
  const id = decodeURIComponent(String(params.id ?? ""));
  const doc = useQuery({ queryKey: ["document", id], queryFn: () => api.getDocument(id), retry: false });
  const [excerpt, setExcerpt] = useState("");
  useEffect(() => {
    const read = () => setExcerpt(excerptFromHash(window.location.hash));
    read();
    window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);
  const pieces = useMemo(() => (doc.data ? highlightPieces(doc.data.content, excerpt) : []), [doc.data, excerpt]);
  const firstMark = useRef<HTMLElement | null>(null);
  const marked = pieces.some((p) => p.mark);
  useEffect(() => {
    if (marked) firstMark.current?.scrollIntoView({ block: "center" });
  }, [marked, doc.data]);

  if (doc.error instanceof ApiError && doc.error.status === 404)
    return (
      <div className="card p-6 text-sm" role="alert">
        This document does not exist or you no longer have access to it.{" "}
        <Link href="/chat" className="text-accent underline">
          Back to chat
        </Link>
      </div>
    );
  const firstIdx = pieces.findIndex((p) => p.mark);
  return (
    <>
      <PageTitle
        sub={
          doc.data ? (
            <>
              {doc.data.source_name} · version {doc.data.version}
              {doc.data.source_updated_at && ` · updated ${new Date(doc.data.source_updated_at).toLocaleDateString()}`}
              {doc.data.external_url && (
                <>
                  {" · "}
                  <SafeExternalLink href={doc.data.external_url}>Open in {doc.data.source_kind === "gdrive" ? "Drive" : "source"}</SafeExternalLink>
                </>
              )}
            </>
          ) : undefined
        }
      >
        {doc.data?.title || (doc.isPending ? "Loading…" : "Document")}
      </PageTitle>
      <ErrorNote error={doc.error} />
      {doc.data && (
        <article aria-label="Document text" className="card p-4">
          {excerpt && !marked && <p className="mb-3 text-xs text-muted">The cited passage was not found in this version of the document (it may have changed).</p>}
          <pre data-testid="document-text" className="whitespace-pre-wrap break-words font-sans text-sm leading-relaxed">
            {pieces.map((p, i) => {
              if (!p.mark) return <span key={i}>{p.text}</span>;
              return (
                <mark key={i} ref={i === firstIdx ? firstMark : undefined} className="rounded bg-warn/30 px-0.5 text-fg">
                  {p.text}
                </mark>
              );
            })}
          </pre>
        </article>
      )}
    </>
  );
}
