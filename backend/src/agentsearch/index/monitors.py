"""Monitor matching in Postgres, for every chunk index backend (it replaced the OpenSearch
percolator so OpenSearch is optional). A monitor matches a new document version when every term of its query
(english-analysed, stemmed) occurs in the title or text: the percolator's multi_match cross_fields operator=and.
Readability is checked afterwards, per monitor owner (projector/loop.py)."""
from uuid import UUID

from agentsearch import db


async def percolate(tenant_id: UUID | str, title: str, text: str) -> list[str]:
    """monitor_ids of this tenant's active monitors matching the document."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """WITH d AS (SELECT to_tsvector('english', %s) AS v)
               SELECT m.id::text AS id FROM monitor m, d
                WHERE m.tenant_id = %s AND m.active
                  AND numnode(plainto_tsquery('english', m.query)) > 0
                  AND d.v @@ plainto_tsquery('english', m.query)""",
            (f"{title}\n{text}", str(tenant_id)))).fetchall()
    return [r["id"] for r in rows]
