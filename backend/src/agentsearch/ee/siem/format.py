"""Event shaping and wire formats: JSON batch, CEF, RFC 5424 syslog with RFC 6587 octet counting."""
import json
import re
import socket
from datetime import UTC, datetime
from typing import Any

CEF_VERSION = "0.1.0"
FACILITY_AUDIT = 13  # "log audit"


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _s(v: Any) -> str | None:
    return None if v is None else str(v)


def event_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """An access_log row (as a dict) as an export event. Redacted rows keep their hashes and carry redacted=true."""
    return {
        "tenant_id": str(row["tenant_id"]), "seq": row["seq"], "at": iso(row["at"]), "action": row["action"],
        "actor_user_id": _s(row["actor_user_id"]), "actor_kind": row["actor_kind"],
        "actor_email": row["actor_email"], "actor_label": row["actor_label"], "key_id": _s(row["key_id"]),
        "query": row["query"], "doc_ids": list(row["doc_ids"] or []), "denied_count": row["denied_count"],
        "run_id": _s(row["run_id"]), "request_id": row["request_id"], "target_type": row["target_type"],
        "target_id": row["target_id"], "details": row["details"], "redacted": row["redacted_at"] is not None,
        "payload_hash": row["payload_hash"], "prev_hash": row["prev_hash"], "entry_hash": row["entry_hash"],
    }


def event_from_anchor(row: dict[str, Any]) -> dict[str, Any]:
    return {"type": "audit_anchor", "tenant_id": str(row["tenant_id"]), "seq": row["seq"],
            "entry_hash": row["entry_hash"], "at": iso(row["at"])}


def json_batch(events: list[dict[str, Any]], sink: str, sent_at: datetime | None = None) -> bytes:
    body = {"events": events, "sink": sink, "sent_at": iso(sent_at or datetime.now(UTC))}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()


def json_line(event: dict[str, Any]) -> str:
    return json.dumps(event, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


# ---- CEF -------------------------------------------------------------------------------------------------------

def cef_header_escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def cef_ext_escape(v: str) -> str:
    return (v.replace("\\", "\\\\").replace("=", "\\=").replace("\r\n", "\\n").replace("\n", "\\n")
            .replace("\r", "\\n"))


def cef_severity(event: dict[str, Any]) -> int:
    if event.get("type") == "audit_anchor":
        return 1
    if event.get("denied_count"):
        return 5
    return 4 if event.get("target_type") else 3


def _epoch_ms(at: str) -> int:
    return int(datetime.fromisoformat(at).timestamp() * 1000)


def to_cef(event: dict[str, Any]) -> str:
    anchor = event.get("type") == "audit_anchor"
    action = "audit_anchor" if anchor else event["action"]
    name = "Audit chain anchor" if anchor else "Audit event: " + action
    ext: list[tuple[str, Any]] = [("rt", _epoch_ms(event["at"])), ("act", action)]
    cs: list[tuple[str, Any]] = [("tenant", event["tenant_id"]), ("seq", event["seq"]),
                                 ("entry_hash", event["entry_hash"])]
    if not anchor:
        target = f"{event['target_type']}/{event['target_id'] or ''}" if event["target_type"] else None
        ext += [("suser", event["actor_email"] or event["actor_label"]), ("suid", event["actor_user_id"]),
                ("request", event["query"]), ("externalId", event["request_id"])]
        if event["denied_count"]:
            ext += [("cn1Label", "denied_count"), ("cn1", event["denied_count"])]
        cs += [("target", target), ("actor_kind", event["actor_kind"]), ("prev_hash", event["prev_hash"])]
    for i, (label, val) in enumerate(cs, 1):
        if val is not None:
            ext += [(f"cs{i}Label", label), (f"cs{i}", val)]
    if not anchor:
        extra = {"redacted": event["redacted"], "payload_hash": event["payload_hash"]}
        if event["doc_ids"]:
            extra["doc_ids"] = event["doc_ids"]
        if event["details"]:
            extra["details"] = event["details"]
        ext.append(("msg", json_line(extra)))
    ext_s = " ".join(f"{k}={cef_ext_escape(str(v))}" for k, v in ext if v is not None)
    head = "|".join(cef_header_escape(x) for x in ("CEF:0", "agentsearch", "agentsearch", CEF_VERSION, action, name))
    return f"{head}|{cef_severity(event)}|{ext_s}"


# ---- syslog ----------------------------------------------------------------------------------------------------

def syslog_line(msg: str, *, severity: int = 6, at: datetime | None = None, hostname: str | None = None) -> str:
    """RFC 5424: <PRI>1 TIMESTAMP HOSTNAME APP-NAME PROCID MSGID STRUCTURED-DATA MSG (SD is '-')."""
    host = re.sub(r"[^\x21-\x7e]", "", hostname or socket.gethostname())[:255] or "-"
    ts = (at or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"<{FACILITY_AUDIT * 8 + severity}>1 {ts} {host} agentsearch - audit - {msg}"


def octet_frame(line: str) -> bytes:
    """RFC 6587 octet counting: MSG-LEN SP SYSLOG-MSG, MSG-LEN in bytes."""
    b = line.encode()
    return str(len(b)).encode() + b" " + b


def syslog_message(event: dict[str, Any], fmt: str, hostname: str | None = None) -> str:
    body = to_cef(event) if fmt == "cef" else json_line(event)
    sev = 4 if cef_severity(event) >= 5 else 6
    return syslog_line(body, severity=sev, hostname=hostname)


# ---- Microsoft Sentinel (Logs Ingestion API) -------------------------------------------------------------------

def sentinel_record(event: dict[str, Any]) -> dict[str, Any]:
    """Flat record for the custom table. `Details` is a dynamic object, `DocIds` a dynamic array."""
    anchor = event.get("type") == "audit_anchor"
    g = event.get
    return {
        "TimeGenerated": event["at"], "Type": "audit_anchor" if anchor else "access", "TenantId": event["tenant_id"],
        "Seq": event["seq"], "Action": "audit_anchor" if anchor else g("action"), "ActorUserId": g("actor_user_id"),
        "ActorKind": g("actor_kind"), "ActorEmail": g("actor_email"), "ActorLabel": g("actor_label"),
        "KeyId": g("key_id"), "Query": g("query"), "DocIds": g("doc_ids") or [], "DeniedCount": g("denied_count"),
        "RunId": g("run_id"), "RequestId": g("request_id"), "TargetType": g("target_type"),
        "TargetId": g("target_id"), "Details": g("details"), "Redacted": bool(g("redacted", False)),
        "PayloadHash": g("payload_hash"), "PrevHash": g("prev_hash"), "EntryHash": event["entry_hash"],
    }


def split_by_size(records: list[dict[str, Any]], limit: int = 900_000) -> list[bytes]:
    """JSON-array bodies, each under `limit` bytes (the API allows 1 MB per call). A single record over the limit
    still goes alone in its own body."""
    bodies: list[bytes] = []
    cur: list[str] = []
    size = 2
    for r in records:
        j = json.dumps(r, separators=(",", ":"), ensure_ascii=False)
        n = len(j.encode()) + 1
        if cur and size + n > limit:
            bodies.append(("[" + ",".join(cur) + "]").encode())
            cur, size = [], 2
        cur.append(j)
        size += n
    if cur:
        bodies.append(("[" + ",".join(cur) + "]").encode())
    return bodies
