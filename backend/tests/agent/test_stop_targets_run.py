"""A stop names its run: chat workflow ids are reused per session, so a stop must never cancel a newer turn."""
from agentsearch.workflows.agent_base import AgentBase

INP = {"run_id": "r2", "tenant_id": "t", "user_id": "u", "tier": "lite"}


def test_stop_for_other_run_is_ignored():
    w = AgentBase()
    w._ctx(INP, "chat")
    w._request_stop("r1")
    assert w._stop is False
    w._request_stop("r2")
    assert w._stop is True


def test_stop_before_start_for_other_run_is_dropped_at_start():
    w = AgentBase()
    w._request_stop("r1")
    w._ctx(INP, "chat")
    assert w._stop is False


def test_untargeted_stop_still_stops():
    w = AgentBase()
    w._ctx(INP, "chat")
    w._request_stop()
    assert w._stop is True
