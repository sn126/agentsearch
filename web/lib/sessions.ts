"use client";

// Chat history lives on the server: `GET /v1/chat/sessions` lists the caller's own
// sessions, newest first, so a session reopens in any browser. Nothing is kept in localStorage.

import { type InfiniteData, useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { useSessionKey } from "./auth";
import type { SessionPage, SessionSummary } from "./types";

export const SESSIONS_KEY = "chat-sessions";

/** An empty session older than this is a leftover and is not listed (the API hides them too; see list_sessions). */
export const EMPTY_SESSION_MAX_AGE_MS = 60 * 60 * 1000;

/**
 * Hide sessions that never got a question and are over an hour old. Done here as well as in the API so a stale
 * list, an older API, or a session that aged past the hour while the page was open never shows "Untitled session".
 * The selected one stays so an open thread never vanishes under the reader.
 */
export function visibleSessions(sessions: SessionSummary[], now = Date.now(), keepId: string | null = null): SessionSummary[] {
  return sessions.filter((s) => {
    if (s.id === keepId || s.message_count > 0 || s.last_message_preview) return true;
    const t = Date.parse(s.updated_at);
    return !Number.isFinite(t) || now - t <= EMPTY_SESSION_MAX_AGE_MS;
  });
}

export function useSessions(keepId: string | null = null) {
  const key = useSessionKey();
  const q = useInfiniteQuery({
    queryKey: [SESSIONS_KEY, key],
    queryFn: ({ pageParam }) => api.listChatSessions(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    enabled: !!key,
  });
  const sessions: SessionSummary[] = visibleSessions(q.data?.pages.flatMap((p) => p.sessions) ?? [], undefined, keepId);
  return { ...q, sessions };
}

export function useSessionActions() {
  const qc = useQueryClient();
  const refresh = () => qc.invalidateQueries({ queryKey: [SESSIONS_KEY] });
  const rename = useMutation({
    mutationFn: (v: { id: string; title: string }) => api.renameChatSession(v.id, v.title),
    onSuccess: (_r, v) => {
      void refresh();
      void qc.invalidateQueries({ queryKey: ["session", v.id] });
    },
  });
  const remove = useMutation({
    mutationFn: (id: string) => api.deleteChatSession(id),
    onSuccess: (_r, id) => {
      qc.removeQueries({ queryKey: ["session", id] });
      // drop it from the list at once so nothing tries to open the deleted session while the list reloads
      qc.setQueriesData<InfiniteData<SessionPage>>({ queryKey: [SESSIONS_KEY] }, (d) =>
        d && { ...d, pages: d.pages.map((p) => ({ ...p, sessions: p.sessions.filter((s) => s.id !== id) })) },
      );
      void refresh();
    },
  });
  return { rename, remove, refresh };
}
