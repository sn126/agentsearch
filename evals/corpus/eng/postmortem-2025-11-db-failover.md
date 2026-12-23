# Postmortem INC-2347: database failover

Last updated: 2025-11-20

Incident INC-2347 lasted 12 minutes on 12 November 2025. During a planned primary failover, writes failed because of a stale DNS cache in the failover proxy. Replica lag at the time was 38 seconds. Fixes: the proxy now re-resolves DNS on every reconnect. Severity: SEV2.
