# Postmortem INC-2291: API gateway outage

Last updated: 2025-09-24

Incident INC-2291 lasted 47 minutes on 17 September 2025 and affected all API traffic. Root cause: an expired TLS certificate on the internal gateway. The renewal reminder had been sent to a decommissioned mailbox. Fixes: certificate expiry alerts now page the on-call engineer, and renewals are automated. Severity: SEV1.
