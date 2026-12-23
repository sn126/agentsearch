# Microsoft connectors: SharePoint Online / OneDrive and Windows file shares (admin guide)

Two connectors for organisations on the Microsoft stack:

- **SharePoint Online / OneDrive** reads document libraries and OneDrive folders through Microsoft Graph with an
  app registration (no user sign-in).
- **Windows file shares (SMB/NTFS)** reads shares on a Windows file server, NAS or Azure Files with a service account,
  together with each file's NTFS permissions. It resolves users and groups in those permissions through Active
  Directory (LDAP).

Both connectors keep each document's source permissions. A person finds a document only if the source would let
them open it. Wherever the mapping cannot be exact, it errs toward showing **less** (see the mapping tables). Neither
connector writes to the source.

Status: both connectors are built and tested against fakes: a fake Microsoft identity platform, Graph and
SharePoint REST server, a Samba server, and an in-memory LDAP directory. They have **not yet run against a live
Microsoft 365 tenant or Active Directory domain**. See "Validating against a live tenant" at the end.

---

## 1. SharePoint Online / OneDrive

### 1.1 App registration (Microsoft Entra admin center, once per tenant)

1. https://entra.microsoft.com → **Identity → Applications → App registrations → New registration**.
   - Name: `agentsearch`.
   - Supported account types: **Accounts in this organizational directory only**.
   - No redirect URI.
2. Note the **Application (client) ID** and **Directory (tenant) ID** shown on the Overview page.
3. Credentials: **certificate (recommended)** or a client secret.
   - Certificate:

     ```sh
     openssl req -x509 -newkey rsa:2048 -nodes -days 730 -subj "/CN=agentsearch" \
       -keyout key.pem -out cert.pem
     cat key.pem cert.pem > agentsearch.pem
     ```

     Upload `cert.pem` only, under **Certificates & secrets → Certificates → Upload certificate**. Give
     `agentsearch.pem` (key + certificate) to the connector form. It is stored encrypted, and only the sync worker
     reads it.
   - Client secret: **Certificates & secrets → Client secrets → New client secret**. Copy the *Value* (not the ID).
     **Limitation:** SharePoint refuses app-only tokens obtained with a secret for its REST API. With a secret, the
     connector cannot list the members of *SharePoint groups* (site Owners / Members / Visitors and custom groups).
     Documents shared only through such groups are then **not visible to anyone** in agentsearch. This is safe
     but incomplete. Use a certificate for full coverage.
4. **API permissions → Add a permission**, all *Application* permissions, then **Grant admin consent**:

| API | Permission | Why | Required |
|---|---|---|---|
| Microsoft Graph | `Sites.Read.All` | list sites and document libraries, read items and their permissions, delta | yes (or Sites.Selected, below) |
| Microsoft Graph | `Files.Read.All` | download file content; read OneDrive drives | yes (or Sites.Selected) |
| Microsoft Graph | `GroupMember.Read.All` | the Entra directory pull (groups and nested membership); `checkMemberGroups` for spot checks | yes |
| Microsoft Graph | `User.Read.All` | users (UPN, mail, guest flag); enumerate OneDrives | yes |
| Microsoft Graph | `Organization.Read.All` | read the tenant's verified domains (what "people in your organization" means) | optional: set *Organization domains* instead |
| SharePoint | `Sites.Read.All` | SharePoint REST: members of SharePoint groups | yes with a certificate; useless with a secret |

All of these permissions are read-only, and none can write. The directory pull for users and groups is a separate
workspace setting (Entra directory). It uses the same app and the `GroupMember.Read.All` / `User.Read.All`
permissions.

#### Least privilege: Sites.Selected

To limit the app to named sites, grant `Sites.Selected` (Graph and SharePoint) **instead of** `Sites.Read.All` and
`Files.Read.All`. Then give the app `read` on each site with an admin account:

```http
POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
{"roles": ["read"], "grantedToIdentities": [{"application": {"id": "<client id>", "displayName": "agentsearch"}}]}
```

or with PnP PowerShell: `Grant-PnPAzureADAppSitePermission -AppId <client id> -DisplayName agentsearch -Site <url> -Permissions Read`.

With Sites.Selected:
- *Sites* must list the site URLs. `all` cannot enumerate sites.
- *Include every user's OneDrive* must be off. OneDrives are personal sites that each need their own grant.
- Reading item permissions with Sites.Selected `read` is documented by Microsoft for Graph `permissions` on
  driveItems. Confirm it during live validation (open item V3 below).

### 1.2 Connector settings

| Field | Meaning |
|---|---|
| Directory (tenant) ID, Application (client) ID | from the app's Overview page |
| Certificate and private key (PEM) / Client secret value | the credential (stored encrypted through the connector secrets API) |
| Sites | `all` (default) or comma-separated site URLs, e.g. `https://contoso.sharepoint.com/sites/finance` |
| Include every user's OneDrive | `true` to index all OneDrives (needs User.Read.All + Files.Read.All) |
| Organization domains | domains that "People in your organization" links and *Everyone* claims stand for; empty = the tenant's verified domains (Organization.Read.All), `*.onmicrosoft.com` excluded |

Advanced keys (JSON config, defaults shown):
- `anonymous_links: "exclude"`. Set `"organization"` to treat "Anyone with the link" as the organisation; it never
  maps to public.
- `cloud: "global"`. Other values: `usgov`, `usgovdod` or `china`.
- `full_reconcile_hours: 168`
- `rediscover_hours: 6`

The **Test connection** button runs these checks in order:
1. credentials parse
2. token
3. the sites are reachable
4. item permissions are readable
5. SharePoint groups are readable (certificate only)
6. organisation domains

Each failure names the fix, for example the missing admin consent or an unregistered certificate.

### 1.3 How syncing works

- **Discovery:** the sites in scope and their document libraries (plus OneDrives). Repeated every
  `rediscover_hours`. A library that disappears or leaves the scope has its documents deleted.
- **Change detection before download:** Graph `driveItem delta` per library, with
  `Prefer: deltashowremovedasdeleted, deltashowsharingchanges`.
  - Each file's revision combines a content part (cTag, size, name, quickXorHash) and a permission part.
  - When both are unchanged, the file is reported unchanged and is neither downloaded nor re-embedded.
  - When only permissions changed, an ACL-only update is applied without download or re-embedding.
- **Permissions:** fetched with JSON `$batch`, 20 items per request.
  - Inheritance: Graph returns each item's effective permissions, inherited ones included. When a folder's sharing
    changes, the files below it do not appear in delta. The connector re-reads the folder's subtree when delta flags
    the folder `sharedChanged`.
- **Deletes:**
  - Delta reports deleted files.
  - Deleting a folder deletes its files silently. When a deleted item is not a known file, the connector sweeps that
    library: it lists ids only and deletes the files that vanished.
  - A full reconcile resets the delta cursors and sweeps every library. It runs every `full_reconcile_hours`.
- **Throttling:** 429 / 503 / 504 responses are retried after `Retry-After`, also inside `$batch`, up to 6 times with
  at most 180 s per wait. Expired delta tokens (410 / `resyncRequired`) start that library's enumeration again.
- **Batches:** the sync fetches at most 20 files per connector call (`MAX_RECORDS`) and saves a checkpoint after
  each batch, so a stopped sync resumes where it left off.

### 1.4 Permission mapping

| SharePoint / Graph permission | agentsearch principal |
|---|---|
| Entra user | `user:<mail>` and `user:<UPN>` (from the site user's login name). A user Graph names only by object id gets `user:entra:<oid>`, linked to the directory-pulled user with that id. |
| Entra security / Microsoft 365 group | `group:entra:<object id>`. Members and nesting come from the Entra directory pull. |
| Microsoft 365 group *owners* claim | `group:entra:<oid>:owners`. No member list is known, so it grants nobody. |
| SharePoint group (Owners / Members / Visitors / custom) | `group:sp:<site collection id>:<group id>`. Its members are read over SharePoint REST (certificate) and reported as membership. |
| *Everyone* / *Everyone except external users* claims, also inside SharePoint groups | `domain:<org domain>` for each organisation domain |
| "People in your organization" link | the same tenant-wide principal `domain:<org domain>` |
| "Specific people" link | each person named on the link |
| "Anyone with the link" (anonymous) | **nothing**. The document carries the `anonymous_link` flag and is excluded by default. |
| "People with existing access" link; expired links; permissions with no roles; applications | nothing |

`domain:<d>` is granted only to workspace members whose address is at a domain the operator verified for the
workspace (`cli verified-domains`). Guests and partner addresses never receive it, which matches SharePoint:
organisation links do not admit guests.

### 1.5 What agentsearch does not replicate (SharePoint)

These are deliberate narrowings, never widenings:
- SharePoint groups with a client secret (above).
- Owners claims.
- Anonymous links.
- Permission levels:
  - Any role (`read`, `write`, `owner`) grants read, as in SharePoint.
  - Limited Access entries carry no role and grant nothing.
  - SharePoint has no deny permissions, so none are mapped.

---

## 2. Windows file shares (SMB / NTFS)

### 2.1 Service account

- Create a dedicated domain account, for example `svc-agentsearch`.
- Give it **Read & execute** on the folders to index, directly or through a group. It must also be able to read
  permissions; *Read permissions* is part of Read & execute.
- Backup Operators membership and administrator rights are **not** needed.
- The account must be allowed by the share permissions. Read is enough.
- SMB 2/3 with signing, and encryption when the server requires it. Kerberos or NTLM come from the account
  credentials.

### 2.2 Directory (LDAP)

- Any domain controller, over `ldaps://dc:636` or `ldap://dc:389` with StartTLS (the default). Any domain user can
  read the attributes used: `objectSid`, `sIDHistory`, `userPrincipalName`, `mail`, `member`/`memberOf`,
  `primaryGroupID`, `tokenGroups`.
- Base DN: the domain's naming context, read from RootDSE by default. Override it with `ldap_base_dn`.
- Without LDAP, only *Everyone*-type entries are understood. Users and groups in permissions are then unresolved,
  so nobody gets access through them.

### 2.3 Connector settings

| Field | Meaning |
|---|---|
| File server | host name (e.g. `files01.corp.example.com`) or the Azure Files host |
| Share paths | comma-separated `share` or `share/folder` |
| Account / Account password | the service account (password stored encrypted) |
| Directory (LDAP) URL, account, password | for SID resolution |
| Everyone means | email domains that *Everyone*, *Authenticated Users* and *Domain Users* stand for; empty = such entries grant nothing |

Advanced keys (JSON config, defaults shown):
- `port: 445`
- `encrypt: false`
- `ldap_starttls: true`
- `ldap_base_dn`
- `full_acl_every_hours: 24`
- `builtin_users_is_everyone: false`

**Test connection** checks:
1. SMB session
2. share access
3. the security descriptor is readable
4. the directory binds and resolves the domain
5. *Everyone* mapping

### 2.4 How syncing works

- Each sync walks the share paths. The walk resumes from a checkpoint that holds a stack of folder and offset.
  Symbolic links and junctions are not followed.
- Change detection, per file, from the directory listing:
  - Name, size and LastWriteTime unchanged, and ChangeTime unchanged: reported unchanged. No security descriptor
    read, no download.
  - Only ChangeTime moved, as an ACL edit does on NTFS: the security descriptor is re-read, giving an ACL-only update
    with no download.
  - Content changed: download, extract, index.
  - Every `full_acl_every_hours`, every file's security descriptor is read again. This catches ACL edits on servers
    that do not move ChangeTime for them. **Samba does not**; it was verified with the test server.
- Deletes: each listed folder is compared with the documents known under it.
- Groups: every group seen in a permission is expanded through LDAP, nested groups included, and reported as
  membership. At the start of each walk, all groups seen before are refreshed, so a membership change in AD
  propagates without any file change.
- Directory errors fail the batch, which is retried. They never index a file with a guessed ACL.

### 2.5 Permission mapping (NTFS DACL → principals)

Only ACEs that grant or deny **read** count: `FILE_READ_DATA`, `GENERIC_READ` or `GENERIC_ALL`.

| ACE | allow | deny |
|---|---|---|
| AD user | `user:<UPN>` (+ `user:<mail>` if different) | same keys, deny |
| AD group (any nesting) | `group:ad:<SID>`; members reported | `group:ad:<SID>`; **plus `public`** if the group has a member that cannot be named (foreign, unresolvable) |
| Everyone, Authenticated Users, NETWORK, Domain Users (-513) | `domain:<d>` for each *Everyone means* domain | `public` (denies everybody) |
| BUILTIN\Users | ignored, or as Everyone with `builtin_users_is_everyone` | `public` |
| other BUILTIN local groups (Administrators, …) | ignored (local to the server) | `public` + the SID key (fail closed) |
| SYSTEM, services, CREATOR OWNER, INTERACTIVE, … | ignored (never a person over SMB) | ignored |
| OWNER RIGHTS | the file's owner | the owner, deny |
| deleted account (SID not in AD, checked against sIDHistory) | ignored | ignored (no token carries it) |
| unknown SID (another domain or forest) | `group:ad:<SID>`, which matches nobody and is listed as unresolved | `group:ad:<SID>` **plus `public`** |
| null DACL | as Everyone | n/a |
| inherit-only ACEs | not applied to the file itself | same |

- Deny wins over allow regardless of ACE order. Windows evaluates in order, so a non-canonical DACL can only make
  agentsearch stricter.
- Inheritance and protected DACLs are already resolved by NTFS: each file's DACL holds the inherited ACEs.
- A property test checks that for random DACLs and random nested groups, agentsearch never grants a read that the
  Windows access check refuses.

### 2.6 What agentsearch does not replicate (SMB)

- **Share-level permissions are not read.** A share that restricts access at the share level, more narrowly than
  NTFS, is not reflected. Keep share permissions at *Everyone: Read* or broader (Microsoft's recommendation) and
  control access with NTFS. Otherwise, index only shares whose share permissions are not narrower than NTFS.
- Dynamic Access Control (claims-based central access policies), conditional ACEs, and object ACEs are not
  evaluated. Object ACEs appear only in AD, not on files.
- Local accounts of the file server are not resolved, so they grant nothing.

---

## 3. Data handled

- Both connectors store each document's text, title and link, plus the permission principals listed above.
- Group memberships the connectors report are written to the identity graph with source `connector:<id>`.
  Deleting the connector removes them along with its documents.
- No content is ever written back to SharePoint or the file server.

## 4. Throughput (synthetic, local)

Synthetic fake-Graph tenant with 100,000 files in 20 libraries. Permission mix:
- 10 % of folders break inheritance
- 2 % of files carry specific-people links
- 1 % carry organisation links
- 0.5 % carry anonymous links

The commands are below. Numbers come from a MacBook (Apple silicon) with the fake server on loopback, so they
measure the connector and product overhead, not Microsoft's latency. Expect throttling to dominate against a real
tenant.

```sh
cd connectors && uv run python -m agentsearch_connectors.sharepoint.bench --items 100000 --max-records 20
cd backend && uv run python -m agentsearch.evals.syncbench --items 10000 --no-embed   # product path
```

Measured 2026-12-17 (one small text file per item; files per connector call = 20, the product default, unless
noted):

| Run | Initial sync | No-change resync | 1 % edited + 1 % re-permissioned |
|---|---|---|---|
| Connector only, 100K, batch 20 | 551 s (182 files/s; 5,000 calls, 5,500 `$batch` requests, 8 SharePoint REST calls) | 0.18 s (20 delta requests) | 3.2 s (1,000 downloads, 990 ACL-only) |
| Connector only, 100K, batch 500 | 145 s (691 files/s) | 0.21 s | 1.3 s |
| Product path, 100K, no embedding | 1,845 s (54 docs/s; writer 519 s) | 0.4 s | 21 s |
| Product path, 10K, no embedding | 125 s (80 docs/s; writer 43 s) | 0.3 s | 1.8 s |
| Product path, 10K, with TEI embedding | 228 s (44 docs/s; writer 144 s) | 0.2 s | 2.4 s |

The product path spends most of its time outside the writer. Each batch of 20 files is a separate connector
process, which brings its own interpreter start, token request and delta page. Larger batches for this connector
are the main lever. A no-change resync costs one delta request per library, whatever the tenant size.

## 5. Validating against a live tenant / domain (checklist)

No live tenant or domain was available while building these connectors. Before relying on them:

- **V1 SharePoint, certificate auth.** A test tenant (Microsoft 365 developer tenant or your own test tenant)
  with the app registration above.
  - Run **Test connection**: all checks should pass.
- **V2 Permission truth.** On 20–50 files covering each row of 1.4 (nested Entra groups, SharePoint groups,
  broken inheritance, each link type, a guest), compare agentsearch's *verify* with SharePoint's
  *Check permissions* for 3–5 users.
  - The SharePoint admin center's "Manage access" is the reference.
- **V3 Sites.Selected.** Repeat V1/V2 with Sites.Selected only, and confirm that driveItem permissions are readable.
- **V4 Delta behaviour.** Change a folder's sharing, delete a folder, rename and move a file, and let a delta token
  expire (wait or force a 410). Check that each change shows up in the next sync.
- **V5 Throttling.** A full sync of a large library. Watch `throttled` / `throttle_wait_ms` in the sync run's stats.
- **V6 SMB.** A Windows Server file server joined to a test domain, with:
  - nested AD groups
  - a deny ACE
  - a protected (broken-inheritance) folder
  - a foreign-forest SID
  - a group with a primary-group member

  Compare agentsearch's *verify* with **Effective Access** in the Advanced Security dialog for 3–5 users.
  Confirm that an ACL-only edit moves ChangeTime on NTFS, which gives a no-download ACL update.
- **V7 LDAP.** LDAPS against a real domain controller with paged results (more than 1000 members) and a cross-domain
  group in the forest.
