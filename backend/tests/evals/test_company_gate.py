"""Company eval gate: the overall-accuracy tolerance used by the model gate."""
from agentsearch.evals import company


def _res(acc: float) -> dict:
    return {"main": {"tier": "base", "accuracy": acc, "cost_per_run": 0.05,
                     "by_shape": {"semantic": {"n": 10, "accuracy": acc}}}}


def test_overall_tolerance():
    base = _res(0.875)
    assert company.check(_res(0.85), base, 0.05) == []
    assert company.check(_res(0.825), base, 0.05) == []  # exactly 5 points
    fails = company.check(_res(0.80), base, 0.05)
    assert any("overall accuracy regression" in f for f in fails)
    assert not any("overall" in f for f in company.check(_res(0.80), base))  # off unless asked
