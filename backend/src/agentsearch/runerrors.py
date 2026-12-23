"""Run failures are stored as a short code (run.error); the API and SSE expose them as {code, message}.

This is the one list of codes a client may see in `error.code` (GET /v1/runs/{id}, chat session messages, the
`error` SSE event). Every response carries `error.message` too, so clients need not keep their own copy.
`llm_http_<status>` codes (the model provider answered with an HTTP error) share one message."""
from typing import Any

MESSAGES = {
    "budget_exhausted": "The budget for this workspace or user has been used up.",
    "run_limit_reached": "This question needed more work than one run at this tier allows, so it was stopped before "
                         "answering. The workspace budget is not used up: try a higher tier or a narrower question.",
    "refusal": "The model declined to answer this request.",
    "internal_error": "The run failed because of an internal error.",
    "abandoned": "The run stopped unexpectedly and was closed.",
    "workflow_unavailable": "The workflow service was unavailable.",
    "start_failed": "The run could not be started.",
    "timed_out": "The run took longer than its time limit and was stopped. Any partial answer is kept.",
    "tool_failed": "A search or document lookup kept failing, so the run was stopped.",
    "llm_failed": "The language model kept failing, so the run was stopped.",
    "llm_unreachable": "The language model service could not be reached.",
    "invalid_tool_json": "The model kept producing an invalid tool request.",
    "invalid_output": "The model's answer did not match the requested output schema.",
}
LLM_HTTP_MESSAGE = "The language model service returned an error."


def known(code: str) -> bool:
    return code in MESSAGES or code.startswith("llm_http_")


def message_for(code: str) -> str:
    if code in MESSAGES:
        return MESSAGES[code]
    if code.startswith("llm_http_"):
        return LLM_HTTP_MESSAGE
    return code


def error_obj(error: Any, message: str | None = None) -> dict[str, str] | None:
    """Normalise a stored or emitted error (None, a code string or an {code, message} dict)."""
    if not error:
        return None
    if isinstance(error, dict):
        code = str(error.get("code") or "error")
        return {"code": code, "message": str(error.get("message") or message_for(code))}
    code = str(error)
    return {"code": code, "message": message or message_for(code)}
