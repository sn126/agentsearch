"""Postgres ChunkIndex (minimal profile, the default): table chunk_index (migrations 0036/0037).

- dense:   pgvector halfvec(384) HNSW, cosine, iterative scan (relaxed order, re-sorted) under the WHERE filter;
- lexical: pg_textsearch BM25 (`<@>`, index chunk_index_bm25) when the extension and its index exist, else the
           built-in tsvector/GIN ranked with ts_rank_cd. ts_rank_cd has no corpus statistics, so the fallback takes
           its candidates from the query's uncommon terms (lexeme frequencies from pg_stats) and ranks them with all
           terms: a cheap stand-in for IDF that keeps latency bounded at scale. Probed once per process;
           AS_PG_LEXICAL forces a mode;
- title:   title_tsv covering "2<75%" of the stemmed query terms (one GIN tsquery), ranked by ts_rank.

Visibility: tenant_id = t AND acl_set_id = ANY(R(u)), where R(u) = acl.visible_set_ids (the acl_visible_sets
predicate: allow overlaps the principals and deny does not; computed under the tenant's RLS, cached
incrementally; the same set list the OpenSearch filter uses). The recall statements themselves run on the system
connection with that explicit tenant predicate: under RLS Postgres will not use a GIN index for `@@` (the text
search operators are not leakproof), which made every lexical query a scan of the tenant's visible chunks.
search() re-checks every hit against document (acl.readable_docs) under RLS.
Lexical statistics (BM25 IDF, pg_stats frequencies) cover all tenants' rows: an accepted side channel;
scores are never shown to users.
"""
import itertools
import logging
import math
import time
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch import acl, db
from agentsearch.config import settings
from agentsearch.index.base import RECALL_K, Recall, title_terms_needed
from agentsearch.types import Principal

log = logging.getLogger("agentsearch.index.pg")

BM25_INDEX = "chunk_index_bm25"
GENERATION = "pg_chunk_index_v1"  # SearchResponse.index_generation
BM25_EXPR = "(title || ' ' || text)"  # must equal the indexed expression (migration 0037)
BM25_DDL = (f"CREATE INDEX IF NOT EXISTS {BM25_INDEX} ON chunk_index USING bm25 ({BM25_EXPR}) "
            "WITH (text_config = 'english')")
# ts_rank_cd weights {D, C, B, A}: title is weight A, text weight B. Equal weights scored best on the retrieval eval
# (title counted twice, as OpenSearch's title^2, was 0.01 lower in nDCG@10; within run-to-run noise).
TS_WEIGHTS = "{0.1, 0.2, 1.0, 1.0}"
TS_NORM = 0  # ts_rank_cd normalisation flags (0: none; chunks have similar lengths). Chosen by the retrieval eval.

_COLS = ("c.tenant_id::text AS tenant_id, c.doc_id, c.doc_version, c.chunk_id, c.ordinal, c.title, c.text, c.uri, "
         "c.connector_id::text AS connector_id, c.source_updated_at")
_SCOPE = ("c.tenant_id = %(t)s AND c.acl_set_id = ANY(%(sets)s::bigint[]) "
          "AND (%(cids)s::uuid[] IS NULL OR c.connector_id = ANY(%(cids)s))")
# A lexeme in more than this many chunks (all tenants, estimated from pg_stats) does not select tsvector candidates
# on its own: ranking tens of thousands of chunks per query is what made the fallback slow at 100 K chunks.
# Small corpora are unaffected (nothing is that common), so ranking there stays exhaustive.
COMMON_ROWS = 2000
FREQ_TTL_S = 300.0

_state: dict = {}  # probe result, per process
_freq: dict = {}  # {"at": monotonic, "freq": {lexeme: share of chunks}} from pg_stats (most common elements)


MAX_COMBINATIONS = 256  # beyond this, "m of n terms" is checked per candidate instead of in the tsquery


async def _lexemes(conn: AsyncConnection, texts: list[str]) -> list[list[str]]:
    """The english-analysed (stemmed, stopwords removed) distinct terms of each text, in one round trip."""
    rows = await (await conn.execute(
        """SELECT tsvector_to_array(to_tsvector('english', t)) AS lex
             FROM unnest(%s::text[]) WITH ORDINALITY AS x(t, i) ORDER BY i""", (texts,))).fetchall()
    return [list(r["lex"]) for r in rows]


def _quote(lexeme: str) -> str:
    return "'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "'"


def _at_least(lex: list[str], m: int) -> str | None:
    """tsquery text matching documents that contain at least m of the lexemes (OR of m-term ANDs); None when that
    takes more than MAX_COMBINATIONS terms. m = 1 is the plain OR."""
    if not lex or m < 1:
        return None
    if m == 1:
        return " | ".join(_quote(x) for x in lex)
    if math.comb(len(lex), m) > MAX_COMBINATIONS:
        return None
    return " | ".join("(" + " & ".join(_quote(x) for x in c) + ")" for c in itertools.combinations(lex, m))


async def _lexeme_freq(conn: AsyncConnection) -> dict[str, float]:
    """Estimated number of chunks containing each common lexeme: pg_stats most_common_elems of chunk_index.tsv
    times the table's row estimate (both kept by ANALYZE/autovacuum; cached). Unlisted lexemes are rarer."""
    now = time.monotonic()
    if _freq and now - _freq["at"] < FREQ_TTL_S:
        return _freq["freq"]
    row = await (await conn.execute(
        """SELECT s.most_common_elems::text::text[] AS elems, s.most_common_elem_freqs AS freqs,
                  (SELECT greatest(reltuples, 0) FROM pg_class WHERE oid = 'public.chunk_index'::regclass) AS n
             FROM pg_stats s
            WHERE s.schemaname = 'public' AND s.tablename = 'chunk_index' AND s.attname = 'tsv'""")).fetchone()
    freq: dict[str, float] = {}
    if row and row["elems"]:  # zip drops the trailing min/max/null-fraction entries of freqs
        freq = {e: float(f) * float(row["n"]) for e, f in zip(row["elems"], row["freqs"])}
    _freq.update(at=now, freq=freq)
    return freq


def _candidates(lex: list[str], rows: dict[str, float]) -> str:
    """tsquery selecting the chunks to rank: any query term that is not very common; if every term is, chunks with
    the two least common terms together (or the least common one alone)."""
    rare = [x for x in lex if rows.get(x, 0.0) <= COMMON_ROWS]
    if rare:
        return _at_least(rare, 1)
    by = sorted(lex, key=lambda x: rows.get(x, 0.0))
    return _at_least(by[:2], min(2, len(by)))


def _vec(v: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in v) + "]"


def _hit(r: dict) -> dict:
    h = dict(r)
    h.pop("s", None)
    h.pop("dist", None)
    sua = h.get("source_updated_at")
    h["source_updated_at"] = sua.isoformat() if sua else None
    return h


async def probe(conn: AsyncConnection) -> dict:
    """Which extensions and indexes exist, and the lexical mode that follows (forced by AS_PG_LEXICAL)."""
    row = await (await conn.execute(
        """SELECT (SELECT extversion FROM pg_extension WHERE extname = 'vector') AS vector,
                  (SELECT extversion FROM pg_extension WHERE extname = 'pg_textsearch') AS pg_textsearch,
                  to_regclass('public.chunk_index_bm25') IS NOT NULL AS bm25_index,
                  current_setting('server_version') AS server_version""")).fetchone()
    want = settings().pg_lexical
    have_bm25 = bool(row["pg_textsearch"] and row["bm25_index"])
    if want == "bm25" and not have_bm25:
        raise RuntimeError("AS_PG_LEXICAL=bm25 but pg_textsearch or its index is missing "
                           "(install the extension, then run `agentsearch index lexical`)")
    mode = "bm25" if (want == "bm25" or (want == "auto" and have_bm25)) else "tsvector"
    note = None
    if mode == "tsvector" and row["pg_textsearch"] and not row["bm25_index"]:
        note = "pg_textsearch is installed but chunk_index_bm25 is missing: run `agentsearch index lexical`"
    elif mode == "tsvector" and want == "auto":
        note = "pg_textsearch not installed (or not preloaded): lexical ranking is ts_rank_cd, not BM25"
    return {"backend": "postgres", "lexical": mode, "vector": row["vector"], "pg_textsearch": row["pg_textsearch"],
            "bm25_index": row["bm25_index"], "server_version": row["server_version"], "note": note}


async def lexical_mode() -> str:
    if "lexical" not in _state:
        async with db.system_conn() as conn:
            _state.update(await probe(conn))
    return _state["lexical"]


def reset_probe() -> None:
    _state.clear()


class PostgresChunkIndex:
    name = "postgres"

    async def setup(self) -> dict:
        reset_probe()
        async with db.system_conn() as conn:
            info = await probe(conn)
        _state.update(info)
        log.info("chunk index: postgres, lexical=%s (pgvector %s, pg_textsearch %s)%s", info["lexical"],
                 info["vector"], info["pg_textsearch"] or "absent", f"; {info['note']}" if info["note"] else "")
        return info

    async def project(self, conn: AsyncConnection, docs: list[tuple[UUID, str]]) -> None:
        """Replace the projection of these documents with their current chunks (system connection, same
        transaction as the outbox claim, so the index and index_state commit together)."""
        if not docs:
            return
        ts, ds = [str(t) for t, _ in docs], [d for _, d in docs]
        await conn.execute(
            """DELETE FROM chunk_index ci USING unnest(%s::uuid[], %s::text[]) AS x(t, d)
               WHERE ci.tenant_id = x.t AND ci.doc_id = x.d""", (ts, ds))
        await conn.execute(
            """INSERT INTO chunk_index (tenant_id, chunk_id, doc_id, doc_version, ordinal, connector_id, acl_set_id,
                                        title, text, uri, source_updated_at, embedding)
               SELECT c.tenant_id, c.chunk_id, c.doc_id, c.doc_version, c.ordinal, d.connector_id, d.acl_set_id,
                      d.title, c.text, d.uri, d.source_updated_at, c.embedding::halfvec
                 FROM unnest(%s::uuid[], %s::text[]) AS x(t, d)
                 JOIN document d ON d.tenant_id = x.t AND d.id = x.d AND NOT d.deleted
                 JOIN chunk c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id AND c.doc_version = d.version
               ON CONFLICT (tenant_id, chunk_id) DO UPDATE SET
                 doc_id = EXCLUDED.doc_id, doc_version = EXCLUDED.doc_version, ordinal = EXCLUDED.ordinal,
                 connector_id = EXCLUDED.connector_id, acl_set_id = EXCLUDED.acl_set_id, title = EXCLUDED.title,
                 text = EXCLUDED.text, uri = EXCLUDED.uri, source_updated_at = EXCLUDED.source_updated_at,
                 embedding = EXCLUDED.embedding""", (ts, ds))

    async def recall(self, p: Principal, texts: list[str], vec: list[float], connector_ids: list[str] | None,
                     k: int = RECALL_K, set_ids: frozenset[int] | None = None) -> Recall:
        if not p.principals:
            return Recall(lists=[[] for _ in range(2 * len(texts) + 1)])
        mode = await lexical_mode()
        if set_ids is None:
            async with db.tenant_conn(p.tenant_id) as conn:
                set_ids = await acl.visible_set_ids(conn, p)
        params = {"t": str(p.tenant_id), "sets": sorted(set_ids), "k": k,
                  "cids": [str(c) for c in connector_ids] if connector_ids is not None else None}
        lists: list[list[dict]] = []
        title_hits: set[str] = set()
        async with db.system_conn() as conn:  # explicit tenant + R(u) predicate in every statement (_SCOPE)
            lexemes = await _lexemes(conn, texts)
            freq = await _lexeme_freq(conn) if mode == "tsvector" else {}
            for t, lex in zip(texts, lexemes):
                lists.append(await self._lexical(conn, mode, {**params, "q": t}, lex, freq))
                th = await self._title(conn, params, lex)
                title_hits |= {h["chunk_id"] for h in th}
                lists.append(th)
            lists.append(await self._knn(conn, {**params, "v": _vec(vec)}))
        return Recall(lists=lists, title_hits=title_hits)

    async def _lexical(self, conn: AsyncConnection, mode: str, params: dict, lex: list[str],
                       freq: dict[str, float]) -> list[dict]:
        if not lex:
            return []
        if mode == "bm25":
            rows = await (await conn.execute(
                f"""SELECT {_COLS}, {BM25_EXPR} <@> to_bm25query(%(q)s, '{BM25_INDEX}') AS s
                      FROM chunk_index c WHERE {_SCOPE} ORDER BY s LIMIT %(k)s""", params)).fetchall()
            # the ordered scan can return non-matching rows (score 0) when the filter is selective: drop them
            return [_hit(r) for r in rows if r["s"] is not None and r["s"] < 0]
        cand = _candidates(lex, freq)
        rows = await (await conn.execute(
            f"""SELECT {_COLS}, ts_rank_cd('{TS_WEIGHTS}', c.tsv, %(rank)s::tsquery, {TS_NORM}) AS s
                  FROM chunk_index c WHERE c.tsv @@ %(cand)s::tsquery AND {_SCOPE}
                 ORDER BY s DESC, c.chunk_id LIMIT %(k)s""",
            {**params, "cand": cand, "rank": _at_least(lex, 1)})).fetchall()
        return [_hit(r) for r in rows]

    async def _title(self, conn: AsyncConnection, params: dict, lex: list[str]) -> list[dict]:
        if not lex:
            return []
        tq = _at_least(lex, title_terms_needed(len(lex)))
        if tq is not None:  # the "2<75%" rule as one GIN-evaluable tsquery (OR of ANDs)
            rows = await (await conn.execute(
                f"""SELECT {_COLS}, ts_rank(c.title_tsv, %(tq)s::tsquery) AS s FROM chunk_index c
                     WHERE c.title_tsv @@ %(tq)s::tsquery AND {_SCOPE}
                     ORDER BY s DESC, c.chunk_id LIMIT %(k)s""", {**params, "tq": tq})).fetchall()
            return [_hit(r) for r in rows]
        rows = await (await conn.execute(  # very long questions: count covered terms per candidate title
            f"""SELECT {_COLS}, ts_rank(c.title_tsv, %(tq)s::tsquery) AS s FROM chunk_index c
                 WHERE c.title_tsv @@ %(tq)s::tsquery AND {_SCOPE}
                   AND (SELECT count(*) FROM unnest(%(lex)s::text[]) l WHERE l = ANY(tsvector_to_array(c.title_tsv)))
                       >= %(need)s
                 ORDER BY s DESC, c.chunk_id LIMIT %(k)s""",
            {**params, "tq": _at_least(lex, 1), "lex": lex, "need": title_terms_needed(len(lex))})).fetchall()
        return [_hit(r) for r in rows]

    async def _knn(self, conn: AsyncConnection, params: dict) -> list[dict]:
        await conn.execute("SELECT set_config('hnsw.ef_search', %s, true), "
                           "set_config('hnsw.iterative_scan', 'relaxed_order', true)",
                           (str(max(settings().pg_ef_search, params["k"])),))
        rows = await (await conn.execute(
            f"""WITH k AS MATERIALIZED (
                  SELECT {_COLS}, c.embedding <=> %(v)s::halfvec AS dist FROM chunk_index c
                   WHERE {_SCOPE} ORDER BY c.embedding <=> %(v)s::halfvec LIMIT %(k)s)
                SELECT * FROM k ORDER BY dist, chunk_id""", params)).fetchall()
        return [_hit(r) for r in rows]

    async def health(self) -> str:
        async with db.system_conn() as conn:
            await conn.execute("SELECT 1 FROM chunk_index LIMIT 1")
        return "ok"

    async def drop_tenant(self, tenant_id: UUID | str) -> None:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM chunk_index WHERE tenant_id = %s", (str(tenant_id),))


async def create_bm25_index() -> dict:
    """Create the BM25 index if pg_textsearch is installed (`agentsearch index lexical`); returns the new probe."""
    async with db.system_conn() as conn:
        info = await probe(conn)
        if info["pg_textsearch"] and not info["bm25_index"]:
            await conn.execute(BM25_DDL)
    reset_probe()
    async with db.system_conn() as conn:
        return await probe(conn)
