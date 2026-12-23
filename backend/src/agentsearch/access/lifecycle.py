"""access_probe in the erasure purge registry (lifecycle/registry.py): a document erasure deletes the probes on the
document, a user erasure the probes naming the user (user_email)."""
from agentsearch import db
from agentsearch.lifecycle.registry import Store, Subject, register, table_store

register(table_store("access.probe_document", "access_probe", column="doc_id", order=45,
                     note="admin access probes: user must / must not see the document"))


def _emails(s: Subject) -> list[str]:
    return [s.email.strip().lower()] if s.email else []


async def _purge_user(s: Subject) -> int:
    if not s.email:
        return 0
    async with db.system_conn() as conn:
        return (await conn.execute("DELETE FROM access_probe WHERE tenant_id = %s AND user_email = ANY(%s)",
                                   (s.tenant_id, _emails(s)))).rowcount


async def _verify_user(s: Subject) -> int:
    if not s.email:
        return 0
    async with db.system_conn() as conn:
        r = await (await conn.execute("SELECT count(*) AS n FROM access_probe WHERE tenant_id = %s "
                                      "AND user_email = ANY(%s)", (s.tenant_id, _emails(s)))).fetchone()
        return int(r["n"])


register(Store("access.probe_user", "table", order=45, user_tables=("access_probe",), purge_user=_purge_user,
               verify_user=_verify_user, note="admin access probes naming the user"))
