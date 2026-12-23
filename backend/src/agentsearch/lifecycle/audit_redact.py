"""Erasure of audit rows (access_log): redact in place, never delete, so the trail of who accessed what stays.

- document erasure: the document id in doc_ids becomes `erased:<sha256(tenant|doc_id)>` (whoever knows the id can
  still prove an access by hashing it; the row no longer names the path or title).
- user erasure: the user's free text (query: searches, questions, monitor queries) is removed, the actor email and
  label become `erased:<sha256(tenant|email)>`, and so does any top-level `details` value equal to the email (admin
  events about the user: user_added, role_changed, ...); actor_user_id, action, time, run id and document refs stay
  (accountability: GDPR Art. 17(3)(b)/(e)).

Hash chain contract (docs/security.md section 2): only payload columns are rewritten, never the skeleton
or the stored payload_hash, so the chain still verifies; every rewrite sets `redaction_reason`
(`erasure:<request id>` for documents, `dsar:<request id>` for data-subject requests) and the 0051 trigger sets
`redacted_at`. This module is the single place that rewrites audit rows. Runs as the system role: the application
role cannot UPDATE access_log.
"""
from agentsearch import db
from agentsearch.lifecycle import erased_ref
from agentsearch.lifecycle.registry import Subject

# rows of the tenant whose details hold the email as a top-level string value
_DETAILS_HAS = ("(jsonb_typeof(details) = 'object' AND EXISTS (SELECT 1 FROM jsonb_each(details) e(k, v) "
                "WHERE jsonb_typeof(e.v) = 'string' AND lower(e.v #>> '{}') = %(email)s))")
_USER_ROWS = ("tenant_id = %(tid)s AND ((actor_user_id = %(uid)s AND (query IS NOT NULL "
              "OR actor_email IS DISTINCT FROM %(ref)s OR actor_label IS DISTINCT FROM %(ref)s)) OR "
              + _DETAILS_HAS + ")")


def _reason(s: Subject) -> str:
    return f"{'dsar' if s.kind == 'user' else 'erasure'}:{s.request_id}"


async def redact_document(s: Subject) -> int:
    async with db.system_conn() as conn:
        cur = await conn.execute(
            "UPDATE access_log SET doc_ids = array_replace(doc_ids, %s, %s), redaction_reason = %s "
            "WHERE tenant_id = %s AND doc_ids @> ARRAY[%s]::text[]",
            (s.doc_id, s.ref, _reason(s), s.tenant_id, s.doc_id))
        return cur.rowcount


async def remaining_document(s: Subject) -> int:
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "SELECT count(*) AS n FROM access_log WHERE tenant_id = %s AND doc_ids @> ARRAY[%s]::text[]",
            (s.tenant_id, s.doc_id))).fetchone()
        return int(r["n"])


def _user_params(s: Subject) -> dict:
    email = (s.email or "").lower()
    # without an email nothing in details is matched (comparisons with NULL are never true)
    return {"tid": s.tenant_id, "uid": s.user_id, "email": email or None, "ref": erased_ref(s.tenant_id, email),
            "reason": _reason(s)}


async def redact_user(s: Subject) -> int:
    p = _user_params(s)
    async with db.system_conn() as conn:
        cur = await conn.execute(
            "UPDATE access_log SET "
            "query = CASE WHEN actor_user_id = %(uid)s THEN NULL ELSE query END, "
            "actor_email = CASE WHEN actor_user_id = %(uid)s THEN %(ref)s ELSE actor_email END, "
            "actor_label = CASE WHEN actor_user_id = %(uid)s THEN %(ref)s ELSE actor_label END, "
            "details = CASE WHEN " + _DETAILS_HAS + " THEN (SELECT jsonb_object_agg(e.k, CASE WHEN "
            "jsonb_typeof(e.v) = 'string' AND lower(e.v #>> '{}') = %(email)s THEN to_jsonb(%(ref)s::text) "
            "ELSE e.v END) FROM jsonb_each(details) e(k, v)) ELSE details END, "
            "redaction_reason = %(reason)s "
            "WHERE " + _USER_ROWS, p)
        return cur.rowcount


async def remaining_user(s: Subject) -> int:
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "SELECT count(*) AS n FROM access_log WHERE " + _USER_ROWS, _user_params(s))).fetchone()
        return int(r["n"])
