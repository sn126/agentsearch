// One place for how a failed run is described to people. Run error codes come from the API (`error.code` on a
// run, or the SSE `error` event); new codes added by the backend fall back to a generic sentence, never the raw code.

export interface RunErrorInfo {
  /** A plain sentence for the person who asked. */
  text: string;
  /** Whether asking the same question again could succeed. */
  retryable: boolean;
}

/** Client-side code: the event stream could not be reached for too long. */
export const LOST_CONNECTION = "lost_connection";

const GENERIC: RunErrorInfo = { text: "Something went wrong while answering. Try again.", retryable: true };

const RUN_ERRORS: Record<string, RunErrorInfo> = {
  abandoned: { text: "The answer stopped responding before it finished.", retryable: true },
  timed_out: { text: "The answer took too long and was stopped.", retryable: true },
  timeout: { text: "The answer took too long and was stopped.", retryable: true },
  tool_failed: { text: "Searching your sources failed, so no answer could be written.", retryable: true },
  search_failed: { text: "Searching your sources failed, so no answer could be written.", retryable: true },
  refusal: { text: "The model declined to answer this question. Try rephrasing it.", retryable: true },
  refused: { text: "The model declined to answer this question. Try rephrasing it.", retryable: true },
  model_error: { text: "The language model returned an error. Try again in a moment.", retryable: true },
  rate_limited: { text: "Too many requests right now. Wait a moment and try again.", retryable: true },
  budget_exceeded: { text: "This question needed more than the remaining budget.", retryable: false },
  budget_exhausted: { text: "The budget for this month is used up. Ask an admin to raise it.", retryable: false },
  run_limit_reached: {
    text: "This question needed more work than one run at this tier allows, so it stopped before answering. Try a higher tier or a narrower question.",
    retryable: false,
  },
  llm_failed: { text: "The language model kept failing. Try again in a moment.", retryable: true },
  llm_unreachable: { text: "The language model service could not be reached. Try again in a moment.", retryable: true },
  invalid_tool_json: GENERIC,
  internal_error: GENERIC,
  workflow_unavailable: { text: "The service is restarting. Try again in a moment.", retryable: true },
  start_failed: { text: "The question could not be started. Try again.", retryable: true },
  cancelled: { text: "The answer was stopped.", retryable: true },
  run_failed: GENERIC,
  [LOST_CONNECTION]: { text: "Lost connection to the answer stream.", retryable: true },
};

/** Plain description of a run error code; unknown or missing codes get the generic sentence. */
export function runErrorInfo(code: string | null | undefined): RunErrorInfo {
  if (code?.startsWith("llm_http_")) return RUN_ERRORS.llm_failed;
  return (code && RUN_ERRORS[code]) || GENERIC;
}

/**
 * What to show for a failed run: the mapped plain sentence for a known code, else the API's `error.message`
 * (when it is a sentence, not just the code echoed back), else the generic sentence.
 */
export function runErrorText(code: string | null | undefined, message?: string | null): RunErrorInfo {
  if (isKnownRunError(code) || code?.startsWith("llm_http_")) return runErrorInfo(code);
  const m = message?.trim();
  if (m && m !== code && /\s/.test(m)) return { text: m, retryable: true };
  return GENERIC;
}

export const isKnownRunError = (code: string | null | undefined): boolean => !!code && code in RUN_ERRORS;
