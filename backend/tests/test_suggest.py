"""/v1/suggest pure parts (no infra): the title query's permission clauses, phrase completion, merge order."""
import uuid

from agentsearch.api.routers.suggest import clean_title, merge, phrases, title_sql
from agentsearch.types import Principal


def principal(ps=("public", "user:a@x.test", "group:eng")):
    return Principal(tenant_id=uuid.uuid4(), user_id=uuid.uuid4(), email="a@x.test", principals=frozenset(ps))


def test_title_sql_always_filters_visibility_and_deleted():
    sql, params = title_sql(principal(), ["brack", "msa"], limit=50)
    assert "NOT d.deleted" in sql and "acl_visible_sets(%s::text[])" in sql
    assert sql.count("%s") == len(params)
    assert params[2] == sorted(["public", "user:a@x.test", "group:eng"])  # the visible-set principals
    assert params[3:5] == ["%brack%", "%msa%"] and params[-1] == 50
    # LIKE wildcards typed by the user are literals
    _, p2 = title_sql(principal(), ["50%_off"])
    assert p2[3] == "%50\\%\\_off%"


def test_phrases_complete_the_typed_word_from_titles():
    t = [("1", "Brackenfield Health Systems MSA - FINAL signed.pdf"), ("2", "Brackenfield Health Systems NDA.pdf"),
         ("3", "Brackenfield_Pilot_Agreement.docx"), ("4", "Invoice INV-2025-014 Brackenfield Health Systems.pdf")]
    assert phrases(t, "brack") == ["Brackenfield", "Brackenfield Health Systems"]
    assert phrases(t, "brackenfield he") == ["Brackenfield Health Systems"]
    assert phrases(t, "brackenfield") == ["Brackenfield Health Systems"]  # the typed word alone completes nothing
    assert phrases(t, "zzz") == [] and phrases(t, "") == []
    # a longer phrase needs two documents and never ends on a stop word; a shorter one carried by the same documents
    assert phrases([("1", "Terms of Service"), ("2", "Terms of Service v2")], "ter") == ["Terms of Service"]  # "Terms" alone: same documents, dropped


def test_clean_title_and_merge():
    assert clean_title("Pilot_Sales_Agreement_X.docx") == "Pilot Sales Agreement X"
    out = merge(["brackenfield msa terms"], [{"kind": "title", "text": "Brackenfield MSA", "doc_id": "d1"}],
                ["Brackenfield MSA", "Brackenfield"], 8)
    assert [s["kind"] for s in out] == ["query", "title", "phrase"]  # duplicate phrase dropped
    assert len(merge(["q"] * 1, [{"kind": "title", "text": f"t{i}"} for i in range(9)], [], 4)) == 4
