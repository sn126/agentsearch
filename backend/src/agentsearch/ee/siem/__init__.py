"""SIEM export of the tamper-evident audit log (ee pack).

Config (env prefix AS_SIEM_, see config.py): `AS_SIEM_SINKS` is a JSON list of sinks, for example
  [{"name":"splunk","kind":"webhook","url":"https://hec.example/events","headers_env":"AS_SIEM_SPLUNK_HEADERS"},
   {"name":"qradar","kind":"syslog","host":"siem.example","port":6514,"transport":"tls","format":"cef"}]
Tokens never appear in the JSON: `headers_env` names an environment variable holding a JSON object of HTTP headers.
Optional `AS_SIEM_BATCH_SIZE` (500), `AS_SIEM_INTERVAL` (cron, default every minute), `AS_SIEM_TIMEOUT_S`; TLS uses
the system trust store plus the sink's `ca_file` or `AS_TLS_CA_FILE`.

Formats: webhook sinks get one JSON object per batch ({"events": [...], "sink", "sent_at"}); syslog sinks get RFC 5424
lines (CEF or JSON body) with RFC 6587 octet-counting over TCP/TLS (UDP is allowed but lossy and not at-least-once).
Every event is an access_log row (tenant_id, seq, at, action, actor, hashes, `redacted` flag) or an `audit_anchor`
event ({type, tenant_id, seq, entry_hash, at}), so a receiver can re-verify the chain against its own copy.

Semantics: a per-(sink, tenant) cursor in siem_cursor (anchors use the sink name '<sink>#anchor', last_seq = last
anchor id) advances only after the receiver accepted the batch. A failed delivery leaves the cursor and records a short
`last_error`, so the same batch is sent again next run: delivery is AT LEAST ONCE. Receivers dedupe on
(tenant_id, seq) (anchors: type + tenant_id + seq + entry_hash). Retention deletes are fine: the cursor continues from
the next existing row.

Microsoft Sentinel (`kind: "sentinel"`, Azure Monitor Logs Ingestion API, DCR-based):
  {"name":"sentinel","kind":"sentinel","dce_endpoint":"https://dce1.westeurope-1.ingest.monitor.azure.com",
   "dcr_immutable_id":"dcr-0123...","stream_name":"Custom-AgentsearchAudit_CL","tenant_id":"<entra tenant>",
   "client_id":"<app id>","client_secret_env":"AS_SIEM_SENTINEL_SECRET"}
The app registration needs the "Monitoring Metrics Publisher" role on the DCR. A token is fetched with the client
credentials flow (scope https://monitor.azure.com/.default) and cached until two minutes before expiry; batches are
split into JSON arrays under 900 KB (the API limit is 1 MB). 200/204 is success; 429/5xx leave the cursor and record
`Retry-After` in last_error (the exporter never sleeps). Sample custom table / DCR stream columns (`Details` is a
dynamic object, `DocIds` a dynamic array; dedupe on TenantId + Seq):
  TimeGenerated datetime, Type string, TenantId string, Seq long, Action string, ActorUserId string,
  ActorKind string, ActorEmail string, ActorLabel string, KeyId string, Query string, DocIds dynamic,
  DeniedCount int, RunId string, RequestId string, TargetType string, TargetId string, Details dynamic,
  Redacted bool, PayloadHash string, PrevHash string, EntryHash string
"""
