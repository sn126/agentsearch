"""Alert rules, state, dedupe and delivery.

`evaluate_and_notify()` runs every rule, compares the findings with `alert_state` and notifies only on changes:
newly firing -> FIRING, previously firing and now absent -> RESOLVED, still firing -> only `last_seen_at`.
Delivery is a structured log line (`agentsearch.alerts`) plus, when `AS_ALERT_WEBHOOK_URL` is set, a JSON POST with
a Slack-compatible `text`. Delivery failures are logged and never roll back the state change.
A rule that raises is reported as its own finding `alerts_rule_error:<rule>`; the other rules still run, and the
rows of the failed rule are left as they were (an unknown is neither a resolve nor a new fire).
"""
import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from agentsearch import db, metrics
from agentsearch.config import settings
from agentsearch.projector.loop import lag_seconds
from agentsearch.tenancy import current_period

log = logging.getLogger("agentsearch.alerts")

SYNC_FAILED_WINDOW_H = 1
PROJECTOR_LAG_S = 300
ERROR_RATE_WINDOW_MIN = 15
ERROR_RATE_THRESHOLD = 0.05
ERROR_RATE_MIN_REQUESTS = 20  # below this many requests in the window the rate is noise; the rule stays quiet
BUDGET_FRACTION = 0.9
CHECK_TIMEOUT_S = 3
WEBHOOK_TIMEOUT_S = 10
HEARTBEAT_KEY = "_evaluator"  # alert_state row touched by every full evaluation

Finding = dict[str, Any]


def finding(rule: str, key: str, severity: str, message: str, **details: Any) -> Finding:
    return {"rule": rule, "key": key, "severity": severity, "message": message, "details": details}


# ---------------------------------------------------------------- component checks (shared with /v1/operator/status)
async def check_opensearch() -> str:
    """OpenSearch cluster status, or "disabled" when no chunk index backend uses it (AS_SEARCH_BACKEND /
    AS_INDEX_BACKENDS): the Postgres chunk index needs no OpenSearch."""
    from agentsearch import index
    from agentsearch.index.mappings import os_client
    if "opensearch" not in index.configured():
        return "disabled"
    try:
        return str((await asyncio.wait_for(os_client().cluster.health(), CHECK_TIMEOUT_S))["status"])
    except Exception as e:
        return f"unavailable: {type(e).__name__}"


async def check_tei(url: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT_S) as c:
            r = await c.get(f"{url}/health")
        return "ok" if r.status_code == 200 else f"http {r.status_code}"
    except Exception as e:
        return f"unavailable: {type(e).__name__}"


def tei_servers() -> dict[str, str]:
    s = settings()
    return {"tei_embed": s.tei_embed_url, "tei_rerank": s.tei_rerank_url, "tei_rerank_fast": s.tei_rerank_fast_url}


async def check_postgres() -> str:
    try:
        async def q():
            async with db.system_conn() as conn:
                await conn.execute("SELECT 1")
        await asyncio.wait_for(q(), CHECK_TIMEOUT_S)
        return "ok"
    except Exception as e:
        return f"unavailable: {type(e).__name__}"


async def check_valkey() -> str:
    from agentsearch import runlog
    try:
        await asyncio.wait_for(runlog.client().ping(), CHECK_TIMEOUT_S)
        return "ok"
    except Exception as e:
        return f"unavailable: {type(e).__name__}"


TASK_BACKLOG_S = 120  # a task claimable for longer than this means no worker is taking that queue


async def check_tasks() -> str:
    """The task substrate: 'ok', or which queues have work no worker has picked up (workers down or saturated)."""
    async def q() -> str:
        async with db.system_conn() as conn:
            rows = await (await conn.execute(
                """SELECT queue, count(*) AS n, extract(epoch FROM now() - min(run_after)) AS age_s FROM task
                   WHERE state = 'queued' AND run_after < now() - make_interval(secs => %s) GROUP BY queue
                   ORDER BY queue""", (TASK_BACKLOG_S,))).fetchall()
        if not rows:
            return "ok"
        return "stalled: " + ", ".join(f"{r['queue']} {r['n']} waiting {float(r['age_s']):.0f}s" for r in rows)
    try:
        return await asyncio.wait_for(q(), CHECK_TIMEOUT_S)
    except Exception as e:
        return f"unavailable: {type(e).__name__}"


async def check_projector_lag() -> float | None:
    try:
        return await asyncio.wait_for(lag_seconds(), CHECK_TIMEOUT_S)
    except Exception:
        return None


# ---------------------------------------------------------------- rules
async def rule_sync_failed() -> list[Finding]:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT sr.connector_id, c.name AS connector, t.name AS workspace, count(*) AS failures,
                      max(COALESCE(sr.finished_at, sr.started_at)) AS last_at
               FROM sync_run sr JOIN connector c ON c.id = sr.connector_id JOIN tenant t ON t.id = sr.tenant_id
               WHERE sr.status = 'failed'
                 AND COALESCE(sr.finished_at, sr.started_at) > now() - make_interval(hours => %s)
               GROUP BY sr.connector_id, c.name, t.name""", (SYNC_FAILED_WINDOW_H,))).fetchall()
    return [finding("sync_failed", f"sync_failed:{r['connector_id']}", "warning",
                    f"sync of connector '{r['connector']}' in workspace '{r['workspace']}' failed "
                    f"{r['failures']}x in the last {SYNC_FAILED_WINDOW_H}h",
                    workspace=r["workspace"], connector=r["connector"], connector_id=str(r["connector_id"]),
                    failures=r["failures"], last_failed_at=r["last_at"].isoformat()) for r in rows]


async def rule_erasure_overdue() -> list[Finding]:
    """Erasures past their SLA (due_at) and not completed (data lifecycle). Counts per workspace only:
    the alert never names the subject."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT t.name AS workspace, r.tenant_id, count(*) AS n, min(r.due_at) AS oldest_due
               FROM erasure_request r JOIN tenant t ON t.id = r.tenant_id
               WHERE r.state IN ('scheduled', 'running', 'failed') AND r.due_at < now()
               GROUP BY t.name, r.tenant_id""")).fetchall()
    return [finding("erasure_overdue", f"erasure_overdue:{r['tenant_id']}", "critical",
                    f"{r['n']} erasure request(s) in workspace '{r['workspace']}' are past their SLA",
                    workspace=r["workspace"], overdue=r["n"], oldest_due_at=r["oldest_due"].isoformat())
            for r in rows]


async def rule_projector_lag() -> list[Finding]:
    lag = await lag_seconds()
    if lag > PROJECTOR_LAG_S:
        return [finding("projector_lag", "projector_lag", "critical",
                        f"projector is {lag:.0f}s behind (threshold {PROJECTOR_LAG_S}s)", lag_seconds=round(lag, 1))]
    return []


async def rule_error_rate() -> list[Finding]:
    """5xx / total over the last 15 minutes above 5%, but only when at least 20 requests were seen (a single
    failure among a handful of requests is not an outage)."""
    total, errors = await metrics.http_counts(ERROR_RATE_WINDOW_MIN)
    if total >= ERROR_RATE_MIN_REQUESTS and errors / total > ERROR_RATE_THRESHOLD:
        return [finding("error_rate", "error_rate", "critical",
                        f"{errors}/{total} requests ({errors / total:.1%}) returned 5xx in the last "
                        f"{ERROR_RATE_WINDOW_MIN} min", total=total, errors=errors,
                        window_minutes=ERROR_RATE_WINDOW_MIN)]
    return []


async def rule_tenant_budget() -> list[Finding]:
    from agentsearch.api.routers.operator import _month_bounds
    default = settings().default_tenant_budget_usd
    period = current_period()
    lo, hi = _month_bounds(period)
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT t.id, t.name, COALESCE(t.monthly_budget_usd, %s) AS budget,
                      COALESCE((SELECT sum(r.cost_usd) FROM run r WHERE r.tenant_id = t.id
                                AND r.created_at >= %s AND r.created_at < %s), 0) AS spent
               FROM tenant t""", (default, lo, hi))).fetchall()
    out = []
    for r in rows:
        budget, spent = float(r["budget"]), float(r["spent"])
        if budget > 0 and spent > BUDGET_FRACTION * budget:
            out.append(finding("tenant_budget", f"tenant_budget:{r['id']}", "warning",
                               f"workspace '{r['name']}' has spent ${spent:.2f} of its ${budget:.2f} monthly budget "
                               f"({spent / budget:.0%})", workspace=r["name"], tenant_id=str(r["id"]),
                               spent_usd=round(spent, 4), budget_usd=budget, period=period))
    return out


async def rule_spend_total() -> list[Finding]:
    period, limit = current_period(), settings().alert_spend_usd
    async with db.system_conn() as conn:
        row = await (await conn.execute(
            "SELECT COALESCE(sum(cost_usd), 0) AS usd FROM llm_usage WHERE period = %s", (period,))).fetchone()
    spent = float(row["usd"])
    if spent > limit:
        return [finding("spend_total", "spend_total", "critical",
                        f"LLM spend this month is ${spent:.2f}, over the ${limit:.2f} alert limit",
                        spent_usd=round(spent, 4), limit_usd=limit, period=period)]
    return []


async def rule_component_down() -> list[Finding]:
    names = ["opensearch", *tei_servers()]
    results = await asyncio.gather(check_opensearch(), *(check_tei(u) for u in tei_servers().values()))
    out = []
    for name, status in zip(names, results):
        bad = (status == "red" or status.startswith("unavailable")) if name == "opensearch" else status != "ok"
        if bad:
            out.append(finding("component_down", f"component_down:{name}", "critical",
                               f"{name} is down ({status})", component=name, status=status))
    return out


KIND_TITLES = {"gdrive": "Google Drive", "files": "Folder", "sharepoint": "SharePoint and OneDrive",
               "smb": "Windows file shares"}


def needs_reauth_finding(connector_id: Any, kind: str, name: str, workspace: str) -> Finding:
    return finding("connector_needs_reauth", f"connector_needs_reauth:{connector_id}", "warning",
                   f"{KIND_TITLES.get(kind, kind)} connector {name} needs to be reconnected "
                   f"(workspace '{workspace}')", workspace=workspace, connector=name, connector_id=str(connector_id),
                   kind=kind)


async def rule_connector_needs_reauth() -> list[Finding]:
    """Connectors whose OAuth grant was revoked or expired (status needs_reauth) until someone reconnects them."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT c.id, c.kind, c.name, t.name AS workspace FROM connector c JOIN tenant t ON t.id = c.tenant_id "
            "WHERE c.status = 'needs_reauth'")).fetchall()
    return [needs_reauth_finding(r["id"], r["kind"], r["name"], r["workspace"]) for r in rows]


async def fire_now(f: Finding) -> bool:
    """Record a finding as firing and notify at once, without waiting for the next evaluation (which then sees it
    already firing and stays quiet). Returns False if it was already firing. Never raises."""
    try:
        async with db.system_conn() as conn:
            prev = await (await conn.execute("SELECT firing FROM alert_state WHERE key = %s FOR UPDATE",
                                             (f["key"],))).fetchone()
            if prev is not None and prev["firing"]:
                return False
            await conn.execute(
                "INSERT INTO alert_state (key, rule, severity, firing, message, details, first_fired_at, "
                "last_change_at, last_seen_at) VALUES (%s, %s, %s, true, %s, %s, now(), now(), now()) "
                "ON CONFLICT (key) DO UPDATE SET rule = EXCLUDED.rule, severity = EXCLUDED.severity, firing = true, "
                "message = EXCLUDED.message, details = EXCLUDED.details, first_fired_at = now(), "
                "last_change_at = now(), last_seen_at = now()",
                (f["key"], f["rule"], f["severity"], f["message"], Jsonb(f["details"])))
    except Exception as e:
        log.error("could not record alert %s: %s: %s", f["key"], type(e).__name__, e)
        return False
    await notify("firing", f)
    return True


RULES = {"sync_failed": rule_sync_failed, "projector_lag": rule_projector_lag, "error_rate": rule_error_rate,
         "tenant_budget": rule_tenant_budget, "spend_total": rule_spend_total,
         "component_down": rule_component_down, "connector_needs_reauth": rule_connector_needs_reauth,
         "erasure_overdue": rule_erasure_overdue}


async def run_rules() -> tuple[list[Finding], set[str]]:
    """All findings, plus the names of rules that failed (reported as `alerts_rule_error:<rule>` findings)."""
    findings: list[Finding] = []
    failed: set[str] = set()
    for name, fn in list(RULES.items()):
        try:
            findings.extend(await fn())
        except Exception as e:
            log.exception("alert rule %s failed", name)
            failed.add(name)
            findings.append(finding("alerts_rule_error", f"alerts_rule_error:{name}", "warning",
                                    f"alert rule '{name}' could not be evaluated: {type(e).__name__}: {str(e)[:200]}",
                                    failed_rule=name))
    return findings, failed


# ---------------------------------------------------------------- delivery
def slack_text(status: str, f: Finding) -> str:
    if status == "firing":
        return f":rotating_light: FIRING [agentsearch] {f['rule']}: {f['message']}"
    return f":white_check_mark: RESOLVED [agentsearch] {f['rule']}: {f['message']}"


async def notify(status: str, f: Finding) -> None:
    """Log one structured line and POST to the webhook if configured. Never raises."""
    line = (f"alert {status.upper()} key={f['key']} rule={f['rule']} severity={f['severity']} "
            f"message={f['message']!r} details={f['details']}")
    (log.warning if status == "firing" else log.info)(line)
    url = settings().alert_webhook_url
    if not url:
        return
    body = {"text": slack_text(status, f), "status": status, "key": f["key"], "rule": f["rule"],
            "severity": f["severity"], "message": f["message"], "details": f["details"],
            "at": datetime.now(UTC).isoformat()}
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_S) as c:
            r = await c.post(url, json=body)
        if r.status_code >= 300:
            log.error("alert webhook returned http %s for %s", r.status_code, f["key"])
    except Exception as e:
        log.error("alert webhook delivery failed for %s: %s: %s", f["key"], type(e).__name__, e)


# ---------------------------------------------------------------- evaluate
async def evaluate_and_notify(scope_prefixes: tuple[str, ...] = ()) -> dict[str, Any]:
    """Evaluate, store, notify. `scope_prefixes` (tests) limits which stored keys take part in the comparison, so a
    test with fake rules cannot resolve real alerts of a running deployment."""
    findings, failed = await run_rules()
    current = {f["key"]: f for f in findings}
    fired: list[Finding] = []
    resolved: list[Finding] = []
    async with db.system_conn() as conn:
        rows = await (await conn.execute("SELECT key, rule, severity, firing, message, details FROM alert_state "
                                         "FOR UPDATE")).fetchall()
        state = {r["key"]: r for r in rows if not scope_prefixes or r["key"].startswith(scope_prefixes)}
        for key, f in current.items():
            prev = state.get(key)
            if prev is not None and prev["firing"]:
                await conn.execute(
                    "UPDATE alert_state SET last_seen_at = now(), message = %s, details = %s, severity = %s "
                    "WHERE key = %s", (f["message"], Jsonb(f["details"]), f["severity"], key))
                continue
            await conn.execute(
                "INSERT INTO alert_state (key, rule, severity, firing, message, details, first_fired_at, "
                "last_change_at, last_seen_at) VALUES (%s, %s, %s, true, %s, %s, now(), now(), now()) "
                "ON CONFLICT (key) DO UPDATE SET rule = EXCLUDED.rule, severity = EXCLUDED.severity, firing = true, "
                "message = EXCLUDED.message, details = EXCLUDED.details, first_fired_at = now(), "
                "last_change_at = now(), last_seen_at = now()",
                (key, f["rule"], f["severity"], f["message"], Jsonb(f["details"])))
            fired.append(f)
        for key, prev in state.items():
            if prev["firing"] and key not in current and prev["rule"] not in failed:
                await conn.execute("UPDATE alert_state SET firing = false, last_change_at = now() WHERE key = %s",
                                   (key,))
                resolved.append({"rule": prev["rule"], "key": key, "severity": prev["severity"],
                                 "message": prev["message"], "details": prev["details"]})
        if not scope_prefixes:  # evaluator heartbeat: never firing; /v1/operator/status reads its last_seen_at
            await conn.execute(
                "INSERT INTO alert_state (key, rule, severity, firing, message) "
                "VALUES (%s, 'heartbeat', 'info', false, 'alert evaluator ran') "
                "ON CONFLICT (key) DO UPDATE SET last_seen_at = now()", (HEARTBEAT_KEY,))
    for f in fired:
        await notify("firing", f)
    for f in resolved:
        await notify("resolved", f)
    return {"firing": sorted(current), "fired": [f["key"] for f in fired],
            "resolved": [f["key"] for f in resolved], "rule_errors": sorted(failed)}
