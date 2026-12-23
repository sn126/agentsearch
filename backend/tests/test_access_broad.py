"""Broad-entry and sensitivity classification for the overshared-content report (access/broad.py); no database."""
import pytest

from agentsearch.access import broad
from agentsearch.access.reach import UserIndex


@pytest.mark.parametrize("key,name,want", [
    ("public", None, "public"),
    ("domain:acme.test", None, "domain"),
    ("link:org", None, "link"),
    ("link:anyone", None, "link"),
    ("group:everyone@acme.test", None, "everyone"),
    ("group:all-staff@acme.test", None, "everyone"),
    ("group:All Users", None, "everyone"),
    ("group:entra:8f1c", "Everyone except external users", "everyone"),
    ("group:entra:9a2b", "Domain Users", "everyone"),
    ("group:finance@acme.test", "Finance", None),
    ("group:allocation-team@acme.test", None, None),
    ("user:all@acme.test", None, None),
])
def test_classify_names(key, name, want):
    assert broad.classify(key, display_name=name, members=1, population=100) == want


def test_large_group_threshold_scales_with_the_workspace():
    assert broad.large_group_threshold(4) == broad.LARGE_GROUP_MIN
    assert broad.large_group_threshold(1000) == 250
    assert broad.classify("group:eng", kind="group", members=250, population=1000) == "large_group"
    assert broad.classify("group:eng", kind="group", members=249, population=1000) is None
    assert broad.classify("user:a@x", kind="user", members=1000, population=1000) is None


def test_sensitivity_and_score():
    s = broad.sensitivity("contract", "Master services agreement (confidential)")
    assert {x["kind"] for x in s} == {"doc_type", "title"}
    assert [x["value"] for x in s if x["kind"] == "title"] == ["agreement", "confidential"]
    assert broad.sensitivity("other", "Tallowmere Health Analytics raises Series B") == []
    assert broad.sensitivity(None, "Salary bands 2027")[0]["value"] == "salary"
    assert broad.score(0.5, []) == 0.5
    assert broad.score(1.0, s) == 2.5  # doctype doubles, two title words add half
    assert broad.score(1.0, [{"kind": "title", "value": w} for w in "abcdefg"]) == 2.0  # title words cap at +1


def test_user_index_reach_matches_set_semantics():
    ix = UserIndex(users={i: {"key": f"user:{i}"} for i in range(1, 6)},
                   by_key={"public": {1, 2, 3, 4, 5}, "group:a": {1, 2}, "group:b": {2, 3}, "user:4": {4}})
    assert ix.audience(["group:a"], []) == {1, 2}
    assert ix.audience(["group:a", "group:b"], ["group:a"]) == {3}  # deny wins over allow
    assert ix.reach(["public"], []) == 5
    assert ix.reach(["public"], ["group:b"]) == 3
    assert ix.reach(["group:unknown"], []) == 0
    assert ix.reach(["user:4", "group:a"], ["user:9"]) == 3
