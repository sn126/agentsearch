"use client";

import { useState } from "react";
import { ChatThread } from "@/components/chat/ChatThread";
import { SetupChecklist } from "@/components/SetupChecklist";
import { ErrorNote, RequireKey } from "@/components/ui";
import { useSessionActions, useSessions } from "@/lib/sessions";
import type { SessionSummary } from "@/lib/types";

export default function ChatPage() {
  return (
    <RequireKey feature="chat">
      <Chat />
    </RequireKey>
  );
}

function Chat() {
  const [picked, setPicked] = useState<string | null>(null);
  const { sessions, isPending, error, hasNextPage, fetchNextPage, isFetchingNextPage } = useSessions(picked);
  const { refresh } = useSessionActions();
  // "New session" opens an unsaved draft at once (no request, so nothing can race it); the thread creates the
  // session on its first send. With no sessions at all, the draft is what the page shows.
  const [draft, setDraft] = useState<number | null>(null);
  // A draft that got saved keeps its React key, so the running answer is not remounted when it gains an id.
  const [adopted, setAdopted] = useState<{ key: string; id: string } | null>(null);
  const selected = draft !== null ? null : (picked ?? sessions[0]?.id ?? null);
  const showDraft = selected === null && !isPending;
  const threadKey = selected === null ? `draft-${draft ?? 0}` : adopted?.id === selected ? adopted.key : selected;

  const newSession = () => {
    if (selected !== null) setDraft((d) => (d ?? 0) + 1);
  };
  const onCreated = (id: string) => {
    setAdopted({ key: threadKey, id });
    setPicked(id);
    setDraft(null);
    void refresh();
  };

  return (
    <div className="space-y-4">
      <SetupChecklist page="chat" />
      <div className="grid min-h-[70vh] grid-cols-1 gap-4 md:grid-cols-[15rem_1fr]">
        <aside aria-label="Chat sessions" className="space-y-2">
          <button type="button" className="btn w-full justify-center" onClick={newSession}>
            New session
          </button>
          <ErrorNote error={error} />
          <ul className="space-y-0.5">
            {showDraft && (
              <li>
                <div aria-current="true" className="rounded-md bg-surface px-2 py-1.5 text-sm font-medium">
                  <span className="block truncate">New session</span>
                  <span className="block text-[10px] font-normal text-muted">not saved yet</span>
                </div>
              </li>
            )}
            {sessions.map((s) => (
              <SessionRow
                key={s.id}
                s={s}
                selected={s.id === selected}
                onPick={() => {
                  setPicked(s.id);
                  setDraft(null);
                }}
                onDeleted={() => setPicked(null)}
              />
            ))}
            {isPending && <li className="px-2 text-xs text-muted">Loading…</li>}
          </ul>
          {hasNextPage && (
            <button type="button" className="btn w-full justify-center text-xs" onClick={() => void fetchNextPage()} disabled={isFetchingNextPage}>
              {isFetchingNextPage ? "Loading…" : "Show older"}
            </button>
          )}
          <p className="px-2 text-[11px] text-muted">Your sessions are saved to your account and open on any device.</p>
        </aside>
        <section aria-label="Conversation" className="min-w-0">
          {isPending && selected === null ? (
            <div className="card p-6 text-sm text-muted">Loading…</div>
          ) : (
            <ChatThread key={threadKey} sessionId={selected} onCreated={onCreated} />
          )}
        </section>
      </div>
    </div>
  );
}

function SessionRow({ s, selected, onPick, onDeleted }: { s: SessionSummary; selected: boolean; onPick: () => void; onDeleted: () => void }) {
  const { rename, remove } = useSessionActions();
  const [mode, setMode] = useState<"view" | "rename" | "delete">("view");
  const [title, setTitle] = useState(s.title);
  const name = s.title || "Untitled session";
  const err = rename.error ?? remove.error;

  if (mode === "rename")
    return (
      <li>
        <form
          className="flex items-center gap-1"
          onSubmit={(e) => {
            e.preventDefault();
            const t = title.trim();
            if (!t || t === s.title) return setMode("view");
            rename.mutate({ id: s.id, title: t }, { onSuccess: () => setMode("view") });
          }}
        >
          <label className="sr-only" htmlFor={`rename-${s.id}`}>
            Session name
          </label>
          <input
            id={`rename-${s.id}`}
            className="input min-w-0 flex-1 py-1 text-sm"
            value={title}
            maxLength={200}
            autoFocus
            onChange={(e) => setTitle(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && setMode("view")}
          />
          <button type="submit" className="btn px-2 py-1 text-xs" disabled={rename.isPending}>
            Save
          </button>
        </form>
        {err && <p role="alert" className="px-2 text-xs text-bad">{err.message}</p>}
      </li>
    );

  if (mode === "delete")
    return (
      <li role="group" aria-label={`Delete ${name}`} className="rounded-md border border-bad/40 bg-bad/5 p-2 text-xs">
        <p>Delete &ldquo;{name}&rdquo; and its answers? This cannot be undone.</p>
        {err && <p role="alert" className="mt-1 text-bad">{err.message}</p>}
        <div className="mt-2 flex gap-2">
          <button
            type="button"
            className="btn btn-danger px-2 py-1 text-xs"
            disabled={remove.isPending}
            onClick={() => remove.mutate(s.id, { onSuccess: () => (selected ? onDeleted() : undefined) })}
          >
            {remove.isPending ? "Deleting…" : "Delete"}
          </button>
          <button type="button" className="btn px-2 py-1 text-xs" onClick={() => setMode("view")}>
            Cancel
          </button>
        </div>
      </li>
    );

  return (
    <li className="group flex items-center">
      <button
        type="button"
        onClick={onPick}
        aria-current={selected ? "true" : undefined}
        title={s.last_message_preview || undefined}
        className={`min-w-0 flex-1 rounded-md px-2 py-1.5 text-left text-sm ${selected ? "bg-surface font-medium" : "text-muted hover:text-fg"}`}
      >
        <span className="block truncate">{name}</span>
        <span className="block text-[10px] font-normal text-muted">
          {new Date(s.updated_at).toLocaleDateString()} · {s.message_count / 2 || 0} {s.message_count === 2 ? "question" : "questions"}
        </span>
      </button>
      <button
        type="button"
        aria-label={`Rename session ${name}`}
        title="Rename"
        onClick={() => {
          setTitle(s.title);
          setMode("rename");
        }}
        className="px-1 text-xs text-muted opacity-0 hover:text-fg focus:opacity-100 group-hover:opacity-100"
      >
        Rename
      </button>
      <button
        type="button"
        aria-label={`Delete session ${name}`}
        title="Delete"
        onClick={() => setMode("delete")}
        className="px-1 text-xs text-muted opacity-0 hover:text-bad focus:opacity-100 group-hover:opacity-100"
      >
        ×
      </button>
    </li>
  );
}
