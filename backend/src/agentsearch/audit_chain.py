"""Verifier for the per-tenant audit hash chain (migration 0051_audit_chain.sql; docs/security.md "Audit chain").

The database computes the hashes at insert time (trigger access_log_chain). This module recomputes them independently
in Python from the stored column values and checks, per tenant:
  - seq is contiguous from the pruned anchor (pruned_seq + 1) to the head (audit_chain_head.seq), and no row exists at
    or below the anchor (retention deletes oldest rows first);
  - the first row's prev_hash is the anchor hash (genesis when nothing was pruned), every later prev_hash is the
    previous row's entry_hash, and the last entry_hash is the head hash;
  - entry_hash = sha256(skeleton, payload_hash, prev_hash) for every row;
  - payload_hash = sha256(payload) for every row that is not redacted (redacted rows: links only);
  - every daily anchor (audit_anchor) still in range matches the row at its seq.
A database superuser can still rewrite the whole chain and the head; the defence against that is the external copy
of the anchors (logs, SIEM export), which `verify(..., anchors=...)` can be given.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC
from uuid import UUID

from agentsearch import db

BATCH = 5000


def _f(v: str | None) -> str:
    return "~" if v is None else f"{len(v)}:{v}"


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def genesis(tenant_id: UUID | str) -> str:
    return _sha(f"agentsearch-audit-genesis:{tenant_id}")


def _str(v) -> str | None:
    return None if v is None else str(v)


def payload_hash(r: dict) -> str:
    doc_ids = None if r["doc_ids"] is None else json.dumps(list(r["doc_ids"]), ensure_ascii=False,
                                                           separators=(",", ":"))
    return _sha("".join(_f(x) for x in (
        r["actor_email"], r["actor_label"], _str(r["key_id"]), r["query"], doc_ids, _str(r["denied_count"]),
        r["request_id"], r["target_type"], r["target_id"], r["details_text"])))


def entry_hash(r: dict) -> str:
    at = r["at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return _sha("".join(_f(x) for x in (
        str(r["tenant_id"]), str(r["seq"]), at, _str(r["actor_user_id"]), r["actor_kind"], r["action"],
        _str(r["run_id"]), r["payload_hash"], r["prev_hash"])))


@dataclass
class Report:
    tenant_id: str
    ok: bool = True
    rows: int = 0
    redacted: int = 0
    first_seq: int | None = None
    head_seq: int = 0
    pruned_seq: int = 0
    anchors_checked: int = 0
    problems: list[str] = field(default_factory=list)

    def fail(self, msg: str) -> None:
        self.ok = False
        if len(self.problems) < 50:
            self.problems.append(msg)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


COLUMNS = ("id, tenant_id, seq, at, actor_user_id, actor_kind, action, run_id, actor_email, actor_label, key_id, "
           "query, doc_ids, denied_count, request_id, target_type, target_id, details::text AS details_text, "
           "payload_hash, prev_hash, entry_hash, redacted_at")


async def verify(tenant_id: UUID | str, anchors: Iterable[tuple[int, str]] = ()) -> Report:
    """Verify one tenant's chain. `anchors`: extra (seq, entry_hash) pairs from an external copy."""
    rep = Report(str(tenant_id))
    async with db.system_conn() as conn:
        head = await (await conn.execute(
            "SELECT seq, head_hash, pruned_seq, pruned_hash FROM audit_chain_head WHERE tenant_id = %s",
            (tenant_id,))).fetchone()
        if head is None:
            n = (await (await conn.execute("SELECT count(*) AS n FROM access_log WHERE tenant_id = %s",
                                           (tenant_id,))).fetchone())["n"]
            if n:
                rep.fail(f"{n} audit rows but no chain head")
            return rep
        rep.head_seq, rep.pruned_seq = head["seq"], head["pruned_seq"]
        below = (await (await conn.execute(
            "SELECT count(*) AS n FROM access_log WHERE tenant_id = %s AND seq <= %s",
            (tenant_id, head["pruned_seq"]))).fetchone())["n"]
        if below:
            rep.fail(f"{below} row(s) at or below the pruned anchor seq {head['pruned_seq']} (a row in the middle "
                     "was deleted, or retention is still running)")
        db_anchors = {(a["seq"], a["entry_hash"]) for a in await (await conn.execute(
            "SELECT seq, entry_hash FROM audit_anchor WHERE tenant_id = %s AND seq > %s",
            (tenant_id, head["pruned_seq"]))).fetchall()}
    want_anchor: dict[int, set[str]] = {}
    for s, h in [*db_anchors, *anchors]:
        if s > head["pruned_seq"]:
            want_anchor.setdefault(int(s), set()).add(h)

    expect_seq, expect_prev = head["pruned_seq"] + 1, head["pruned_hash"]
    last = head["pruned_seq"]
    while True:
        async with db.system_conn() as conn:
            rows = await (await conn.execute(
                f"SELECT {COLUMNS} FROM access_log WHERE tenant_id = %s AND seq > %s ORDER BY seq LIMIT %s",
                (tenant_id, last, BATCH))).fetchall()
        for r in rows:
            rep.rows += 1
            if rep.first_seq is None:
                rep.first_seq = r["seq"]
            if r["seq"] != expect_seq:
                rep.fail(f"seq gap: expected {expect_seq}, found {r['seq']} (rows deleted)")
            if r["prev_hash"] != expect_prev:
                rep.fail(f"seq {r['seq']}: prev_hash does not match the previous entry (chain broken)")
            if entry_hash(r) != r["entry_hash"]:
                rep.fail(f"seq {r['seq']}: entry_hash mismatch (skeleton or hash altered)")
            if r["redacted_at"] is not None:
                rep.redacted += 1
            elif payload_hash(r) != r["payload_hash"]:
                rep.fail(f"seq {r['seq']}: payload altered without a redaction mark")
            if r["seq"] in want_anchor:
                rep.anchors_checked += 1
                if want_anchor[r["seq"]] != {r["entry_hash"]}:
                    rep.fail(f"seq {r['seq']}: does not match the recorded anchor (chain rewritten)")
            expect_seq, expect_prev = r["seq"] + 1, r["entry_hash"]
            last = r["seq"]
        if len(rows) < BATCH:
            break
    if last != head["seq"]:
        rep.fail(f"chain ends at seq {last} but the head says {head['seq']} (tail deleted)")
    elif expect_prev != head["head_hash"]:
        rep.fail("the last entry does not match the head hash")
    for s in want_anchor:
        if s > last:
            rep.fail(f"anchor at seq {s} is beyond the end of the chain (tail deleted)")
    return rep


async def verify_all(tenant: str | None = None) -> list[Report]:
    async with db.system_conn() as conn:
        if tenant:
            rows = await (await conn.execute("SELECT id FROM tenant WHERE name = %s OR id::text = %s",
                                             (tenant, tenant))).fetchall()
        else:
            rows = await (await conn.execute("SELECT id FROM tenant ORDER BY name")).fetchall()
    return [await verify(r["id"]) for r in rows]
