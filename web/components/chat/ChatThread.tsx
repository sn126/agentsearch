"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { Fragment, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { buildLookup, CitedText } from "@/components/Citations";
import { StepTrace } from "@/components/StepTrace";
import { SuggestList } from "@/components/SuggestList";
import { ErrorNote, FailureNote, RedactedNotice, StatusDot, TierSelect } from "@/components/ui";
import { disabledTiers, pickTier, useBudget } from "@/lib/budget";
import { api, ApiError } from "@/lib/api";
import { isWeakAnswer, progressSteps, routeOf } from "@/lib/progress";
import { isRedacted } from "@/lib/redaction";
import { LOST_CONNECTION } from "@/lib/runErrors";
import { SESSIONS_KEY } from "@/lib/sessions";
import { applySuggestion } from "@/lib/suggest";
import { CONTINUE_MESSAGE, nextTier, TIER_HELP } from "@/lib/tiers";
import type { AnswerPath, ChatMessage, ChatMode, Source, Tier } from "@/lib/types";
import { useSuggest } from "@/lib/useSuggest";
import { isRunDone, useRunStream, type RunView } from "@/lib/useRunStream";
import { listedSources, SourceCards, SourcesDisclosure } from "./InstantSources";
import { ProgressSteps } from "./ProgressSteps";

const schema = z.object({ message: z.string().trim().min(1, "Type a message").max(8000) });

/** What the send returned for the live run: the route and the instant sources (shown before the first event). */
interface Instant {
  runId: string;
  path?: AnswerPath;
  reason?: string;
  sources: Source[];
}

type SendArg = string | { message: string; tier?: Tier; mode?: ChatMode };

/**
 * One conversation. `sessionId` null is a new, unsaved session: the first send creates it (one request) and reports
 * it through `onCreated`; every message goes to the session this thread shows.
 */
export function ChatThread({ sessionId, onCreated }: { sessionId: string | null; onCreated?: (id: string) => void }) {
  const qc = useQueryClient();
  const router = useRouter();
  const session = useQuery({
    queryKey: ["session", sessionId],
    queryFn: () => api.getSession(sessionId!),
    enabled: sessionId !== null,
  });
  const [liveRunId, setLiveRunId] = useState<string | null>(null);
  const [pendingText, setPendingText] = useState<string | null>(null);
  const [instant, setInstant] = useState<Instant | null>(null);
  const [tier, setTier] = useState<Tier>("base");
  const [traces, setTraces] = useState<Record<string, RunView>>({});
  const [streamAttempt, setStreamAttempt] = useState(0);
  const view = useRunStream(liveRunId, streamAttempt);
  const budget = useBudget();
  const disabled = disabledTiers(budget.data);
  const effTier = pickTier(tier, budget.data);
  const done = liveRunId !== null && isRunDone(view);
  const endRef = useRef<HTMLDivElement>(null);

  // The instant sources seed the live view, so [Sn] in the streaming answer resolve at once; the stream's replays
  // of the same sids merge in place.
  const liveInstant = instant && instant.runId === liveRunId ? instant : null;
  const liveView = useMemo<RunView>(() => {
    if (!liveInstant?.sources.length) return view;
    return { ...view, sources: { ...Object.fromEntries(liveInstant.sources.map((s) => [s.sid, s])), ...view.sources } };
  }, [view, liveInstant]);
  const liveRoute = routeOf(view.events);
  const livePath = liveRoute.path ?? liveInstant?.path;

  // Attach to a run that is already active when the session loads (e.g. after a reload or a 409).
  const activeOnServer = session.data?.active_run_id ?? null;
  if (activeOnServer && !liveRunId && !traces[activeOnServer]) setLiveRunId(activeOnServer);

  // When the live run ends: keep its trace (derived during render), then reload the session,
  // which returns the stored answer with read-time redaction applied.
  if (done && liveRunId && traces[liveRunId] !== liveView) setTraces((t) => ({ ...t, [liveRunId]: liveView }));
  useEffect(() => {
    if (!done || !liveRunId || !sessionId) return;
    const id = liveRunId;
    qc.invalidateQueries({ queryKey: ["session", sessionId] }).then(() => {
      setLiveRunId((cur) => (cur === id ? null : cur));
      setPendingText(null);
    });
    qc.invalidateQueries({ queryKey: ["budget"] });
    qc.invalidateQueries({ queryKey: [SESSIONS_KEY] }); // title, last activity and counts changed
  }, [done, liveRunId, qc, sessionId]);

  const formRef = useRef<HTMLFormElement>(null);
  // Auto-scroll moves the window only as far as the end of the messages sits just above the composer, clamped to
  // the page (never past the content). Opening a session or adding a message jumps there; a streaming answer is
  // followed only while the reader is already near the bottom, so reading earlier messages is not interrupted.
  const messageCount = session.data?.messages.length;
  useEffect(() => {
    const id = requestAnimationFrame(() => scrollToComposer(endRef.current, formRef.current, "jump"));
    return () => cancelAnimationFrame(id);
  }, [sessionId, messageCount, pendingText, liveInstant]);
  useEffect(() => {
    const id = requestAnimationFrame(() => scrollToComposer(endRef.current, formRef.current, "follow"));
    return () => cancelAnimationFrame(id);
  }, [view.answer.length, view.events.length]);

  const form = useForm<z.infer<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { message: "" } });
  const send = useMutation({
    mutationFn: async (arg: SendArg) => {
      const { message, tier: sendTier = effTier, mode = "auto" } = typeof arg === "string" ? { message: arg } : arg;
      if (sessionId === null) {
        const r = await api.sendFirstMessage({ message, tier: sendTier, mode, sessionId: null });
        onCreated?.(r.session_id); // the parent keeps this thread mounted and now passes the id
        return r;
      }
      return api.sendMessage(sessionId, message, sendTier, mode);
    },
    onMutate: (arg) => setPendingText(typeof arg === "string" ? arg : arg.message),
    onSuccess: (r) => {
      form.reset();
      setInstant({ runId: r.run_id, path: r.path, reason: r.reason, sources: r.sources });
      setLiveRunId(r.run_id);
      qc.invalidateQueries({ queryKey: ["session", r.session_id] });
      qc.invalidateQueries({ queryKey: [SESSIONS_KEY] });
      qc.invalidateQueries({ queryKey: ["onboarding"] });
    },
    onError: (e) => {
      setPendingText(null);
      if (e instanceof ApiError && e.status === 409) qc.invalidateQueries({ queryKey: ["session", sessionId] });
      if (e instanceof ApiError && e.code === "budget_exhausted") qc.invalidateQueries({ queryKey: ["budget"] });
    },
  });
  const cancel = useMutation({ mutationFn: (id: string) => api.cancelRun(id) });

  const running = !!liveRunId && !done;
  const busy = running || send.isPending;

  const textRef = useRef<HTMLTextAreaElement | null>(null);
  const suggest = useSuggest({
    disabled: busy,
    onPick: (s) => {
      const a = applySuggestion(s, form.getValues("message"));
      if (a.kind === "submit") {
        form.setValue("message", a.text);
        if (!busy) send.mutate(a.text);
      } else if (a.kind === "open") {
        if (a.external) window.open(a.href, "_blank", "noopener,noreferrer");
        else router.push(a.href);
      } else {
        form.setValue("message", a.value);
        const el = textRef.current;
        el?.focus();
        el?.setSelectionRange(a.value.length, a.value.length);
        return a.value; // keep suggesting for the next word
      }
    },
  });

  const onSubmit = form.handleSubmit(({ message }) => {
    suggest.close();
    if (!busy) send.mutate(message);
  });
  const messages = session.data?.messages ?? [];
  const liveInList = liveRunId && messages.some((m) => m.run_id === liveRunId);
  /** Ask the same question again in this session. */
  const retry = busy ? undefined : (question: string | null) => question && send.mutate(question);
  const questionBefore = (i: number) => {
    const u = messages.slice(0, i).findLast((m) => m.role === "user");
    return u && typeof u.content === "string" ? u.content : null;
  };
  const liveIndex = messages.findIndex((m) => m.run_id === liveRunId && m.role === "assistant");
  const liveQuestion = pendingText ?? (liveIndex >= 0 ? questionBefore(liveIndex) : null);
  const lastAssistant = messages.findLastIndex((m) => m.role === "assistant");
  /** After a run hit its limits: ask again in this session at the next tier, reading what it could not. */
  const continueWith = (m: ChatMessage) => {
    if (busy || !m.limit_reached || m.status !== "completed") return undefined;
    const t = nextTier(m.tier);
    return {
      tier: t,
      cost: TIER_HELP[t].cost,
      blocked: disabled[t],
      go: () => send.mutate({ message: CONTINUE_MESSAGE, tier: t, mode: "research" }),
    };
  };
  /** After a quick answer: the same question through the research loop, at the current tier. */
  const researchDeeper = (question: string | null): ResearchAction | undefined =>
    busy || !question ? undefined : { blocked: disabled[effTier], go: () => send.mutate({ message: question, tier: effTier, mode: "research" }) };

  const live = (question: string | null) => (
    <LiveAnswer
      view={liveView}
      path={livePath}
      reason={liveRoute.reason ?? liveInstant?.reason}
      instantCount={liveInstant?.sources.length ?? 0}
      question={question ?? ""}
      done={done}
      onRetry={retry && (() => retry(question))}
      onReconnect={() => setStreamAttempt((a) => a + 1)}
      onResearch={done && livePath === "quick" ? researchDeeper(question) : undefined}
    />
  );

  return (
    <div className="flex h-full flex-col">
      <div className="mb-3 flex items-center gap-2">
        <h1 className="truncate text-base font-semibold">{sessionId === null ? "New session" : session.data?.title || "Untitled session"}</h1>
        {running && <StatusDot state={view.state} />}
      </div>
      <ErrorNote error={session.error} />

      <ol className="flex-1 space-y-4" aria-label="Messages">
        {sessionId !== null && session.isPending && <li className="text-sm text-muted">Loading…</li>}
        {sessionId === null && !pendingText && (
          <li className="text-sm text-muted">Ask a question about your connected sources. The session is saved when you send it.</li>
        )}
        {messages.map((m, i) => {
          if (m.role === "assistant" && m.run_id && m.run_id === liveRunId) return <Fragment key={m.key}>{live(liveQuestion)}</Fragment>;
          const question = m.role === "assistant" ? questionBefore(i) : null;
          const trace = m.run_id ? traces[m.run_id] : undefined;
          const path = m.path ?? (trace ? routeOf(trace.events).path : undefined);
          return (
            <Message
              key={m.key}
              m={m}
              trace={trace}
              path={path}
              question={question ?? ""}
              latest={i === lastAssistant}
              onRetry={retry && (i === lastAssistant || m.status === "failed") ? () => retry(question) : undefined}
              onContinue={i === lastAssistant ? continueWith(m) : undefined}
              onResearch={m.status === "completed" && path === "quick" ? researchDeeper(question) : undefined}
            />
          );
        })}
        {liveRunId && !liveInList && (
          <>
            {pendingText && <Message m={{ key: "pending", role: "user", content: pendingText }} />}
            {live(liveQuestion)}
          </>
        )}
        {!liveRunId && send.isPending && pendingText && (
          <>
            <Message m={{ key: "pending", role: "user", content: pendingText }} />
            <li className="max-w-[92%]">
              <Working text="Searching your sources…" />
            </li>
          </>
        )}
      </ol>
      <div ref={endRef} />

      <form ref={formRef} onSubmit={onSubmit} className="sticky bottom-0 mt-4 space-y-2 border-t border-border bg-bg pt-3" noValidate>
        {send.error instanceof ApiError && send.error.status === 409 ? (
          <p role="alert" className="rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm text-warn">
            A run is already active for this session. Wait for it to finish or stop it.
          </p>
        ) : (
          <ErrorNote error={send.error} />
        )}
        <label htmlFor="msg" className="sr-only">
          Message
        </label>
        <Composer form={form} textRef={textRef} suggest={suggest} autoFocus={sessionId === null} onSubmit={onSubmit} />
        <div className="flex items-center gap-3">
          <TierSelect value={effTier} onChange={setTier} disabled={disabled} />
          <span className="text-xs text-bad" role="alert">
            {form.formState.errors.message?.message}
          </span>
          <div className="ml-auto flex gap-2">
            {running && (
              <button type="button" className="btn btn-danger" onClick={() => cancel.mutate(liveRunId!)} disabled={cancel.isPending}>
                {cancel.isPending ? "Stopping…" : "Stop"}
              </button>
            )}
            <button type="submit" className="btn btn-primary" disabled={busy}>
              {send.isPending ? "Sending…" : "Send"}
            </button>
          </div>
        </div>
        <ErrorNote error={cancel.error} />
      </form>
    </div>
  );
}

/**
 * The question box: a textarea (Enter sends, Shift+Enter is a new line) with autocomplete. A textarea may not be a
 * combobox, so it uses the textbox variant: aria-autocomplete, aria-controls and aria-activedescendant on the
 * textarea, with the shared listbox above it.
 */
function Composer({
  form,
  textRef,
  suggest,
  autoFocus,
  onSubmit,
}: {
  form: ReturnType<typeof useForm<z.infer<typeof schema>>>;
  textRef: RefObject<HTMLTextAreaElement | null>;
  suggest: ReturnType<typeof useSuggest>;
  autoFocus: boolean;
  onSubmit: () => void;
}) {
  const reg = form.register("message");
  return (
    <div className="relative">
      <textarea
        id="msg"
        rows={3}
        className="input resize-y"
        placeholder="Ask about your sources…  (Enter to send, Shift+Enter for a new line)"
        aria-invalid={!!form.formState.errors.message}
        // a new session opens ready to type
        autoFocus={autoFocus}
        {...reg}
        {...suggest.aria}
        ref={(el) => {
          reg.ref(el);
          textRef.current = el;
        }}
        onChange={(e) => {
          void reg.onChange(e);
          suggest.onInput(e.target.value);
        }}
        onFocus={suggest.prefetch}
        onBlur={(e) => {
          void reg.onBlur(e);
          suggest.close();
        }}
        onKeyDown={(e) => {
          if (suggest.onKeyDown(e)) return;
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            onSubmit();
          }
        }}
      />
      <SuggestList s={suggest} placement="above" label="Question suggestions" />
    </div>
  );
}

/** Where the window should be so the end of the messages sits just above the composer, within the page. */
export function composerScrollTarget(endBottom: number, scrollY: number, formHeight: number, viewport: number, pageHeight: number): number {
  const want = endBottom + scrollY + formHeight + 16 - viewport;
  return Math.round(Math.max(0, Math.min(want, pageHeight - viewport)));
}

function scrollToComposer(end: HTMLElement | null, form: HTMLElement | null, mode: "jump" | "follow") {
  if (!end || !form || typeof window === "undefined") return;
  const target = composerScrollTarget(
    end.getBoundingClientRect().bottom, window.scrollY, form.offsetHeight, window.innerHeight, document.documentElement.scrollHeight,
  );
  if (mode === "follow" && (target <= window.scrollY || target - window.scrollY > window.innerHeight / 2)) return;
  if (Math.abs(target - window.scrollY) > 1) window.scrollTo({ top: target, behavior: mode === "follow" ? "smooth" : "auto" });
}

type ContinueAction = { tier: Tier; cost: string; blocked?: string; go: () => void };
type ResearchAction = { blocked?: string; go: () => void };

/** "Quick answer" or "Researched" (while live: "Researching"). */
export function PathBadge({ path, live, reason }: { path?: AnswerPath; live?: boolean; reason?: string }) {
  if (!path) return <span>Answer</span>;
  const research = path === "research";
  return (
    <span
      title={reason}
      data-testid="path-badge"
      className={`rounded-full border px-2 py-px text-[11px] font-medium ${research ? "border-accent/30 bg-accent/10 text-accent" : "border-border bg-surface text-muted"}`}
    >
      {research ? (live ? "Researching" : "Researched") : "Quick answer"}
    </span>
  );
}

/** Offer to run the question through the research loop; prominent when the quick answer looks weak. */
export function ResearchDeeper({ action, weak }: { action: ResearchAction; weak: boolean }) {
  const button = (
    <button
      type="button"
      className={`btn px-2.5 py-1 text-xs ${weak ? "btn-primary" : ""}`}
      onClick={action.go}
      disabled={!!action.blocked}
      title={action.blocked ?? "Ask again with the research loop: it reads more of your documents and takes longer."}
    >
      <svg aria-hidden viewBox="0 0 16 16" className="h-3.5 w-3.5" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
        <circle cx="7" cy="7" r="4.25" />
        <path d="M10.2 10.2L13.5 13.5" />
      </svg>
      Research deeper
    </button>
  );
  if (!weak)
    return (
      <div className="mt-2" data-testid="research-deeper">
        {button}
      </div>
    );
  return (
    <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2 rounded-md border border-border bg-surface px-3 py-2 text-xs" data-testid="research-deeper">
      <span className="text-muted">This quick answer may be incomplete. Research reads more of your documents and takes a little longer.</span>
      <span className="ml-auto">{button}</span>
    </div>
  );
}

/** A quiet in-progress line. */
function Working({ text }: { text: string }) {
  return (
    <p className="flex items-center gap-2 text-sm text-muted" aria-live="polite">
      <span aria-hidden className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
      {text}
    </p>
  );
}

function Message({
  m,
  trace,
  path,
  question = "",
  latest = false,
  onRetry,
  onContinue,
  onResearch,
}: {
  m: ChatMessage;
  trace?: RunView;
  path?: AnswerPath;
  question?: string;
  latest?: boolean;
  onRetry?: () => void;
  onContinue?: ContinueAction;
  onResearch?: ResearchAction;
}) {
  if (m.role === "user")
    return (
      <li className="flex justify-end">
        <div className="max-w-[85%] whitespace-pre-wrap rounded-lg bg-surface px-3 py-2">
          {isRedacted(m.content) ? <RedactedNotice /> : String(m.content ?? "")}
        </div>
      </li>
    );
  const lookup = buildLookup(trace?.sources ?? m.sources, m.basis);
  const conf = m.basis?.answer?.confidence;
  const redacted = isRedacted(m.content);
  const text = typeof m.content === "string" ? m.content : "";
  const steps = trace && path === "research" ? progressSteps({ events: trace.events, answer: trace.answer, done: true }) : [];
  return (
    <li className="max-w-[92%]">
      <div className="mb-1.5 flex items-center gap-2 text-xs text-muted">
        <PathBadge path={path} />
        {m.status && m.status !== "completed" && <StatusDot state={m.status} />}
        {conf && <span>confidence {conf}</span>}
      </div>
      {!redacted && <SourcesDisclosure sources={listedSources(lookup)} q={question} defaultOpen={latest} />}
      {redacted ? (
        <RedactedNotice />
      ) : m.content ? (
        <CitedText text={String(m.content)} lookup={lookup} />
      ) : (
        <span className="text-sm text-muted">{m.status === "failed" ? "" : "No answer."}</span>
      )}
      {m.status === "failed" && <FailureNote code={m.error?.code ?? "run_failed"} message={m.error?.message ?? ""} onRetry={onRetry} />}
      {onContinue && (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted" data-testid="continue-more">
          <span>This answer stopped at the {m.tier ?? "tier"} tier&apos;s limit; some documents were not read.</span>
          <button type="button" className="btn text-xs" onClick={onContinue.go} disabled={!!onContinue.blocked} title={onContinue.blocked}>
            Continue with more sources ({onContinue.tier}, {onContinue.cost})
          </button>
        </div>
      )}
      {onResearch && !redacted && <ResearchDeeper action={onResearch} weak={isWeakAnswer(text, m.basis)} />}
      {steps.length > 0 && (
        <details className="mt-2 text-xs">
          <summary className="cursor-pointer select-none text-muted hover:text-fg">How this was researched · {steps.length} steps</summary>
          <div className="mt-2">
            <ProgressSteps steps={steps} live={false} />
          </div>
        </details>
      )}
      {trace && <StepTrace events={trace.events} progress={trace.progress} />}
    </li>
  );
}

function LiveAnswer({
  view,
  path,
  reason,
  instantCount,
  question,
  done,
  onRetry,
  onReconnect,
  onResearch,
}: {
  view: RunView;
  path?: AnswerPath;
  reason?: string;
  instantCount: number;
  question: string;
  done: boolean;
  onRetry?: () => void;
  onReconnect: () => void;
  onResearch?: ResearchAction;
}) {
  const lookup = buildLookup(view.sources);
  const sources = listedSources(lookup);
  const research = path === "research" || view.events.some((e) => e.type === "tool_call");
  const steps = research ? progressSteps({ events: view.events, answer: view.answer, done, instantCount }) : [];
  return (
    <li className="max-w-[92%]">
      <div className="mb-1.5 flex items-center gap-2 text-xs text-muted">
        <PathBadge path={research ? "research" : path} live={!done} reason={reason} />
        <StatusDot state={view.state} />
        {view.connection === "reconnecting" && <span className="text-warn">reconnecting…</span>}
        {view.lost && <span className="text-warn">connection lost</span>}
        {view.progress.sources_considered !== undefined && (
          <span>
            · {view.progress.sources_considered} considered, {view.progress.sources_read ?? 0} read
          </span>
        )}
      </div>
      {sources.length > 0 && (
        <div className="mb-3">
          <SourceCards sources={sources} q={question} />
        </div>
      )}
      {steps.length > 0 && (
        <div className="mb-3">
          <ProgressSteps steps={steps} live={!done} />
        </div>
      )}
      {view.answer ? (
        <CitedText text={view.answer} lookup={lookup} live={!done} />
      ) : view.lost || view.error || steps.length > 0 ? null : (
        <Working text={path === "quick" ? "Writing answer…" : view.state === "connecting" && !path ? "Connecting…" : "Searching sources…"} />
      )}
      {view.error && <FailureNote code={view.errorCode ?? "run_failed"} message={view.error} onRetry={onRetry} />}
      {view.lost && <FailureNote code={LOST_CONNECTION} message="" onRetry={onReconnect} />}
      {onResearch && view.final && <ResearchDeeper action={onResearch} weak={isWeakAnswer(view.answer)} />}
      <StepTrace events={view.events} progress={view.progress} />
    </li>
  );
}
