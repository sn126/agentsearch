"""Bounded cross-encoder reranking.

On a CPU host every TEI rerank request competes for the same few cores: requests issued concurrently do not
finish sooner, they all finish late (processor sharing). So reranking here is
  - sequential within a call (one batch at a time, best candidates first),
  - gated per process and per model by a semaphore (AS_RERANK_CONCURRENCY, default 1), so parallel tool calls
    queue in FIFO order instead of piling onto the reranker together,
  - bounded by a deadline: a batch that cannot start or finish before it is left unscored, and the caller keeps
    retrieval order for whatever is unscored. A timeout or TEI error never fails the call.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass

from agentsearch import tei
from agentsearch.config import settings

log = logging.getLogger(__name__)

MIN_SLICE_S = 0.05  # don't start a batch with less time than this left

# Profiles: what a search mode reranks with, and how much. "cpu" is for hosts where the cross-encoders run on a
# few CPU cores (production): fewer candidates and the fast MiniLM model for deep chunks and extract sentences.
PROFILES: dict[str, dict] = {
    "default": {
        "chunks": {"balanced": 16, "deep": 32},
        "chunk_model": {"balanced": "fast", "deep": "accurate"},
        "sentences": {"balanced": 12, "deep": 48},  # per doc, after the lexical prefilter
        "sentence_model": {"balanced": "fast", "deep": "fast"},
        "extract_sentences": 300,
        "extract_model": "accurate",
    },
    "cpu": {
        "chunks": {"balanced": 12, "deep": 20},
        "chunk_model": {"balanced": "fast", "deep": "fast"},
        "sentences": {"balanced": 10, "deep": 24},
        "sentence_model": {"balanced": "fast", "deep": "fast"},
        "extract_sentences": 64,
        "extract_model": "fast",
    },
}
CHUNK_BATCH = 8  # chunks are up to 512 tokens: small batches keep each request short and cancellable
SENTENCE_BATCH = 64


def profile() -> dict:
    return PROFILES.get(settings().rerank_profile, PROFILES["default"])


def budget_s(mode: str) -> float:
    """Wall-clock budget for all reranking in one search/extract call (deep gets twice the base)."""
    return settings().rerank_budget_s * (2.0 if mode == "deep" else 1.0)


_sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # event loop -> {model: Semaphore}


def _sem(model: str) -> asyncio.Semaphore:
    per_loop = _sems.setdefault(asyncio.get_running_loop(), {})
    if model not in per_loop:
        per_loop[model] = asyncio.Semaphore(max(1, settings().rerank_concurrency))
    return per_loop[model]


@dataclass
class Deadline:
    at: float  # time.monotonic() value

    @classmethod
    def after(cls, seconds: float) -> Deadline:
        return cls(time.monotonic() + seconds)

    def left(self) -> float:
        return self.at - time.monotonic()

    def sooner(self, seconds: float) -> Deadline:
        return Deadline(min(self.at, time.monotonic() + seconds))


@dataclass
class Outcome:
    scores: list[float | None]
    reason: str | None = None  # why scoring stopped early: "budget" | "timeout" | "error"
    batches: int = 0
    waited_s: float = 0.0

    @property
    def scored(self) -> int:
        return sum(s is not None for s in self.scores)

    @property
    def unscored(self) -> int:
        return len(self.scores) - self.scored


async def rerank_bounded(query: str, texts: list[str], *, model: str, batch: int, deadline: Deadline) -> Outcome:
    """Score texts in order, one batch at a time, until done or the deadline. Unscored entries are None."""
    out = Outcome(scores=[None] * len(texts))
    for i in range(0, len(texts), batch):
        if deadline.left() <= MIN_SLICE_S:
            out.reason = "budget"
            break
        sem = _sem(model)
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(sem.acquire(), deadline.left())
        except TimeoutError:
            out.reason = "budget"
            break
        finally:
            out.waited_s += time.monotonic() - t0
        try:
            left = deadline.left()
            if left <= MIN_SLICE_S:
                out.reason = "budget"
                break
            part = await asyncio.wait_for(tei.rerank(query, texts[i : i + batch], model=model, timeout=left), left)
        except TimeoutError:
            out.reason = "timeout"
            log.warning("rerank %s timed out after batch %d of %d texts; keeping retrieval order for the rest",
                        model, out.batches, len(texts))
            break
        except Exception as e:
            out.reason = "error"
            log.warning("rerank %s failed (%s: %s); keeping retrieval order for the rest", model,
                        type(e).__name__, e)
            break
        finally:
            sem.release()
        out.scores[i : i + len(part)] = part
        out.batches += 1
    return out


def fill_in_order(scores: list[float | None]) -> list[float]:
    """Scores for ranking where unscored entries keep their input (retrieval) order below every scored one.

    Cross-encoder scores are sigmoid-normalized (0..1), so unscored entries get strictly decreasing negative
    values; when nothing was scored the result is just the input order."""
    n = len(scores)
    return [s if s is not None else -1.0 - i / (n + 1) for i, s in enumerate(scores)]


def fill_with(scores: list[float | None], fallback: list[float]) -> list[float]:
    """Unscored entries ranked below every scored one, by `fallback` (higher is better, values in [0, 1))."""
    return [s if s is not None else -1.0 + fb for s, fb in zip(scores, fallback)]
