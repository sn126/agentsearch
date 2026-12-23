# Chat fast path and autocomplete

Search-first chat: sources show at once, a fast model streams a cited answer, and only questions that need many
documents run the research loop.

## Turn flow

1. `POST /v1/chat/messages` (new session) or `POST /v1/chat/sessions/{id}/messages`, with `mode` set to `auto`
   (the default), `quick` or `research`.
2. The API runs `retrieval.search` on the user's words (mode `fast`, 8 results, no LLM call) as the asking user, so
   the usual ACL check and the acl_set visibility filter apply. The sources (S1..Sn) are returned in the 202
   response and written to the run log as a step-0 search (`state routing`, `tool_call`, `source` events,
   `tool_result` with `instant: true`) before the task is enqueued.
3. `agentsearch.agent.fastpath.classify` routes the turn with rules (no LLM):
   - **research**: enumeration ("list all", "which customers ..."), count ("how many invoices"), aggregation
     (totals, sums, averages), superlatives, comparisons and trends, multihop joins ("rated High and also in a
     dispute", two ticket ids), follow-ups in a session (short or anaphoric), long questions, the Continue
     message, `mode=research`, or a failed instant search;
   - **quick**: everything else (look-ups).

   All 40 company-eval questions route by their shape (`tests/agent/test_fastpath.py`).
4. **quick**: the worker reads the top 4 documents (`retrieval.extract`, ACL-checked again), picks about 450 tokens of
   lexically relevant sentences from each, and makes one streamed call on the `quick` stage (`llm/routing.py`: Haiku
   5.5, effort low, thinking off, 2048 tokens). The answer cites [Sn] and ends with the Support and Confidence lines.
   It is never marked `limit_reached`; the web offers **Research deeper** (the same question with `mode=research`).
5. **research**: the existing agent loop, with the instant results in its first message (short excerpts) and the
   sources already numbered.

Stored output carries `path`. `GET /v1/runs/{id}?debug=1` reports `path`, `ttfs_ms`, `ttft_ms` and
`instant_search_ms`.

## Model for the quick stage

Haiku 5.5 vs Sonnet 5.5, both at effort low with thinking off, on the 14 company look-ups with identical prompts:
both got 14 of 14 right. Haiku's time to first token was about 0.58 s median (Sonnet about 0.72 s), its total time
about 0.74 s (Sonnet 1.35 s), and it cost about 1/20 as much. To override it, set `[stages] quick = "..."` in the
models file.

## Autocomplete: `GET /v1/suggest?q=&limit=8`

Returns `{suggestions: [{kind, text, doc_id?, label?, source_kind?, external_url?}], took_ms}`, in this order:

- `query`: the caller's own recent chat questions starting with `q` (up to 3; up to 5 when `q` is empty);
- `title`: titles of visible documents containing every typed word, ranked by title start, then word start, then
  anywhere;
- `phrase`: completions of the word being typed, taken from those titles and ranked by how many documents carry them.

Titles and phrases come only from non-deleted documents that pass `acl.visible_clause` for the caller. Other users'
questions are never suggested. Migration 0035 adds `pg_trgm`, a trigram index on `lower(document.title)` and an
index for the caller's recent runs. A leak test (`tests/integration/test_fast_path.py`) tries every prefix of every
title for users with allow, no, and deny access.

## Measuring

`uv run python -m agentsearch.evals.latency chat|suggest|search --api URL --keys users.json` gives p50/p95 over
about 20 company questions. Keys are read from the file and never printed.
