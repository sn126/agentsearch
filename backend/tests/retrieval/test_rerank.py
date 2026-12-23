"""Bounded reranking: sequential batches, per-model gate, time budget, fallback order."""
import asyncio

import httpx
import pytest

from agentsearch import tei
from agentsearch.config import settings
from agentsearch.retrieval import excerpts as ex
from agentsearch.retrieval import rerank as rr


class FakeTei:
    def __init__(self, delay: float = 0.0, fail_after: int | None = None, exc: Exception | None = None):
        self.delay, self.fail_after, self.exc = delay, fail_after, exc
        self.calls: list[tuple[str, int]] = []
        self.in_flight: dict[str, int] = {}
        self.max_in_flight: dict[str, int] = {}

    async def rerank(self, query, texts, batch=64, model="accurate", timeout=None):
        self.in_flight[model] = self.in_flight.get(model, 0) + 1
        self.max_in_flight[model] = max(self.max_in_flight.get(model, 0), self.in_flight[model])
        try:
            self.calls.append((model, len(texts)))
            if self.fail_after is not None and len(self.calls) > self.fail_after:
                raise self.exc or httpx.ConnectError("down")
            await asyncio.sleep(self.delay)
            return [1.0 / (1 + len(t)) for t in texts]
        finally:
            self.in_flight[model] -= 1


@pytest.fixture
def fake(monkeypatch):
    f = FakeTei()
    monkeypatch.setattr(tei, "rerank", f.rerank)
    return f


async def test_sequential_batches_score_everything(fake):
    texts = [f"t{'x' * i}" for i in range(20)]
    o = await rr.rerank_bounded("q", texts, model="fast", batch=8, deadline=rr.Deadline.after(5))
    assert [n for _, n in fake.calls] == [8, 8, 4]
    assert o.unscored == 0 and o.reason is None and o.batches == 3
    assert fake.max_in_flight["fast"] == 1


async def test_gate_serializes_concurrent_calls_per_model(fake, monkeypatch):
    monkeypatch.setattr(settings(), "rerank_concurrency", 1)
    fake.delay = 0.02
    texts = ["a"] * 16
    await asyncio.gather(*(rr.rerank_bounded("q", texts, model="fast", batch=8, deadline=rr.Deadline.after(5))
                           for _ in range(3)),
                         rr.rerank_bounded("q", texts, model="accurate", batch=8, deadline=rr.Deadline.after(5)))
    assert fake.max_in_flight == {"fast": 1, "accurate": 1}


async def test_budget_cuts_off_and_keeps_partial_scores(fake):
    fake.delay = 0.15
    o = await rr.rerank_bounded("q", ["a"] * 40, model="fast", batch=8, deadline=rr.Deadline.after(0.4))
    assert 0 < o.scored < 40 and o.reason in ("budget", "timeout")
    assert o.scores[: o.scored] == [0.5] * o.scored and o.scores[o.scored :] == [None] * o.unscored


async def test_slow_request_times_out_without_raising(fake):
    fake.delay = 2.0
    o = await rr.rerank_bounded("q", ["a"] * 4, model="accurate", batch=8, deadline=rr.Deadline.after(0.2))
    assert o.scored == 0 and o.reason == "timeout"


@pytest.mark.parametrize("exc", [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), ValueError("bad json")])
async def test_reranker_error_degrades_instead_of_raising(fake, exc):
    fake.fail_after, fake.exc = 1, exc
    o = await rr.rerank_bounded("q", ["a"] * 24, model="fast", batch=8, deadline=rr.Deadline.after(5))
    assert o.scored == 8 and o.reason == "error"


async def test_gate_released_after_timeout(fake):
    fake.delay = 1.0
    await rr.rerank_bounded("q", ["a"], model="fast", batch=8, deadline=rr.Deadline.after(0.1))
    fake.delay = 0.0
    o = await rr.rerank_bounded("q", ["a"], model="fast", batch=8, deadline=rr.Deadline.after(1))
    assert o.scored == 1


def test_fill_in_order_keeps_retrieval_order_below_scored():
    filled = rr.fill_in_order([0.2, 0.9, None, None])
    order = sorted(range(4), key=lambda i: -filled[i])
    assert order == [1, 0, 2, 3]
    nothing = rr.fill_in_order([None, None, None])
    assert sorted(range(3), key=lambda i: -nothing[i]) == [0, 1, 2]


def test_fill_with_lexical_fallback_for_excerpts():
    sents = ["Office hours are flexible.", "Employees get 27 days of paid time off.", "Lunch is provided."]
    scores = rr.fill_with([None, None, None], ex.lexical_scores(sents, "paid time off days"))
    assert ex.select_top(sents, scores, 12) == sents[1]
    mixed = rr.fill_with([0.01, None, None], ex.lexical_scores(sents, "paid time off days"))
    assert mixed[0] > mixed[1] > mixed[2]


def test_cpu_profile_uses_fast_model_and_fewer_candidates(monkeypatch):
    monkeypatch.setattr(settings(), "rerank_profile", "cpu")
    p = rr.profile()
    assert p["chunk_model"]["deep"] == "fast" and p["extract_model"] == "fast"
    d = rr.PROFILES["default"]
    assert p["chunks"]["deep"] < d["chunks"]["deep"] and p["extract_sentences"] < d["extract_sentences"]
    monkeypatch.setattr(settings(), "rerank_budget_s", 4.0)
    assert rr.budget_s("balanced") == 4.0 and rr.budget_s("deep") == 8.0
