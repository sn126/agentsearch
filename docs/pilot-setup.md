# Workspace setup: the admin's checklist

This is the checklist a workspace admin follows to take a fresh workspace to one that people can rely on. The
admin console walks through the same steps: **Admin → Setup** (`/admin`) shows each step as done, to do, or "look at
this", with a link to the page that fixes it.

`agentsearch <command>` means `python -m agentsearch.cli <command>` on the deployment (inside the api container). The
operator (whoever runs the deployment) does the "Before you start" part; everything after it happens in the browser.

## Before you start (operator)

1. The deployment is running and migrated (`agentsearch migrate`), with the KEK configured (docs/security.md §1).
2. A workspace and its first admin exist (`agentsearch bootstrap --tenant <workspace> --user <admin email>`), and the admin can sign
   in (API key at first; single sign-on comes in step 1).
3. Verified email domains are set if documents are shared with "everyone at <domain>"
   (`agentsearch domains --tenant <workspace> --domain acme.com`). Without this, domain-wide sharing grants nothing (it narrows,
   never widens).
4. Model routing is configured: the preset (`AS_MODEL_PRESET`), the models file (`AS_MODELS_FILE`) for customer
   endpoints such as Azure OpenAI or a local model server, and `AS_LOCAL_MODELS_ONLY=true` when nothing may leave the
   boundary. `agentsearch model routes` prints the table the console shows.
5. Optional: `AS_ADMIN_MODEL_DOCTOR=false` turns off running the model doctor from the console (the operator then
   runs `agentsearch model doctor <model> --save`).

## Roles

| Role | Sees in the admin console |
| --- | --- |
| admin | everything, and is the only role that changes things (members, roles, connectors, erasure, retention, doctor runs) |
| security_admin | models (read), connectors and permissions, coverage, access review and probes, oversharing, audit, erasure receipts, SCIM tokens |
| auditor | audit (viewer, verification, export) and erasure receipts only; no document titles beyond what the audit log holds |
| member | no admin console |

Access review shows permission metadata and document titles, never content, and every such view is audited.

## The steps

Each step says where to do it, how the console decides it is done, and what to do when it is not.

### 1. Connect your identity provider

**Where:** Settings → Single sign-on. Enter the OIDC issuer, client id and secret of Entra ID, Okta or Google, and
the allowed email domains; use **Test** before saving.
**Done when:** single sign-on is configured for the workspace.
**If not:** keep using API keys for the admin until it is; members cannot sign in with their work accounts.

### 2. Sync users and groups

Document permissions name groups (`group:finance@acme.com`, Entra group ids). They grant access only to people the
workspace knows are in those groups.

**Where:** Admin → Members & roles → SCIM tokens. Create a token (shown once), then in your identity provider's
provisioning settings set the SCIM base URL shown next to it (`<api>/scim/v2`) and the token. For a scheduled
directory pull instead (Google Workspace, Entra ID Graph), the operator runs
`agentsearch directory configure --tenant <workspace> ...` (see `--help`).
**Done when:** the identity provider has called SCIM with the token, or a directory pull has completed.
**Look at this when:** a token exists but was never used, or a directory is configured but has not finished a sync.
Directory runs and their errors are on Admin → Connectors & permissions.

### 3. Connect a document source

**Where:** Connectors (`/connectors`). Add the source (SharePoint/OneDrive, file share, Google Drive) and wait for
the first sync.
**Done when:** a sync has completed and documents are indexed.
**If not:** open the connector's details for sync errors and skipped files (with reasons: too large, unsupported,
export refused).

### 4. Check that permissions resolve

**Where:** Admin → Connectors & permissions.
**Done when:** every document has permissions and every person or group they name is known.
**Look at this when:**
- *Documents without permissions*: the source reported no ACL; nobody can see them (fail closed). Fix the sharing at
  the source or the connector's permission mapping, then sync again.
- *Unresolved principals*: an ACL names a user or group the workspace does not know. It grants nothing until the
  directory or a sign-in creates it. Usually step 2 is incomplete (a group not in the SCIM scope), or the entry is
  stale at the source.

### 5. Run the model doctor

**Where:** Admin → Models. The table shows which model serves each stage (plan, read, answer, extract, judge, quick)
at each run tier (lite, base, core, pro), whether it is local, and whether the routing is valid.
**Do:** press **Run doctor** for each model in the table. The doctor makes a few short calls to the model's endpoint
(for a hosted model these are billed by the provider) and classifies what the model can really do (T1 to T3). A
measured tier can only lower what the configuration declared; a stage whose model falls below the stage's minimum is
flagged.
**Done when:** every routed model has a doctor result and the routing has no problems.
**Note:** the API uses the new measurement at once; workers pick it up when they restart.

### 6. Verify access with leak probes

**Where:** Admin → Access → Access probes.
**Do:** add at least two probes from your real estate: one document a person **must** see (expect *allow*) and one
they **must not** see (expect *deny*), for example an HR salary file and someone outside HR, or a board paper and a
contractor. Use **Why can this user see this document?** on the same page to see the path from the person through
their groups to the allow or deny entry that decides it (deny always wins).
**Done when:** there is at least one allow and one deny probe, and all pass. **Run all** re-checks them; run it again
after any directory or sharing change.
**Look at this when:** a probe fails. The explanation names the entry and the group path responsible; fix it at the
source (or in the directory), sync, and re-run.

### 7. Review overshared content (recommended)

**Where:** Admin → Oversharing.
The report lists documents that unusually broad audiences can open, most exposed and most sensitive first:
- shared with everyone (*public*), with a whole domain, through an organisation-wide or anonymous sharing link, or
  with an "Everyone"/"All users" group;
- through a group of at least a quarter of all users (minimum 10);
- or simply reachable by more than half of all users.
Sensitivity uses the fact layer's document type (contracts, invoices, purchase orders, security assessments) and
title words (salary, confidential, passport, ...). Each row links to the source to fix the sharing there, and to the
explain view. Assistants answer from anything a user can technically open, so fix sharing at the source before
people rely on answers.
**Done when:** the report has been opened once (recorded in the audit log).

### 8. Set retention and legal hold

**Where:** Admin → Erasure & retention.
Deployment defaults apply until you set your own: chat history 90 days, superseded document versions 30 days, deleted
documents purged one hour after the source deletes them, unseen documents kept. A **legal hold** (workspace or per
connector) stops every automatic deletion; explicit erasure requests still run.
**Done when:** at least one policy or a legal hold is set for the workspace.
Erasure requests (a document, or a person's data on request) are filed on the same page; each completes within the
SLA (24 h by default) and leaves a receipt whose digest you can verify.

### 9. Assign security and audit roles (recommended)

**Where:** Admin → Members & roles. Give your security team *security_admin* and your internal audit *auditor*.
**Done when:** at least one person holds one of these roles.

### 10. Verify the audit trail (recommended)

**Where:** Admin → Audit → Verify chain.
The audit log is a per-workspace hash chain (docs/security.md §2). Verification recomputes it and reports the first
problem, if any. Exports (CSV, JSON) are themselves recorded in the audit log.
**Done when:** the last verification found the chain intact.

## API reference (for automation)

| Endpoint | Permission |
| --- | --- |
| `GET /v1/tenant/setup` (this checklist) | tenant.manage |
| `GET /v1/tenant/models`, `POST /v1/tenant/models/doctor {model, save}` | models.read / models.manage |
| `GET /v1/tenant/access/connectors` (permission status, unresolved principals, directory runs) | access.review |
| `GET /v1/tenant/coverage` | coverage.read |
| `GET /v1/tenant/access/explain?user=&doc_id=`, `GET /v1/tenant/access/audience?doc_id=` | access.review |
| `GET /v1/tenant/access/overshared` | access.review |
| `GET|POST /v1/tenant/access/probes`, `POST /v1/tenant/access/probes/run`, `DELETE /v1/tenant/access/probes/{id}` | access.review |
| `GET /v1/tenant/audit?actor=&action=&since=&until=`, `GET /v1/tenant/audit.csv`, `GET /v1/tenant/audit.json`, `GET /v1/tenant/audit/verify` | audit.read |
| erasure requests, receipts, tombstones, retention (docs/data-lifecycle.md) | erasure.read / erasure.manage |
| members and roles, SCIM tokens, API keys | users.manage / scim.manage |

## Known limits

- The overshared report and the audience view compute reach over every active user principal on each request. That
  is fine at pilot scale (thousands of users and ACL sets); it has not been measured at 100K documents and more.
- A connector that cannot enumerate who holds a sharing link should map the link to a `link:<kind>` ACL key
  (`link:org`, `link:anyone`) so the report can flag it.
- Model routing itself is deployment configuration (models file), reviewed like code; the console shows it and runs
  the doctor but does not edit it.
