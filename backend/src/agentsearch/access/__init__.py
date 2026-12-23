"""Access review for admins: why can user U see document D, who can see D, which documents are
overshared, per-connector permission status, and pilot access probes.

Everything here reads ACL metadata (acl_set, the identity graph) and document titles, never document content, and is
served only to `access.review` (admin, security_admin). The verdicts use the same rule as every read path
(acl.py): visible iff (allow ∩ P ≠ ∅) ∧ (deny ∩ P = ∅), P = the user's closure keys ∪ {public} ∪ {domain:<d>} for a
verified domain; explain() also asks Postgres (acl.visible_clause) and reports the authoritative answer.

  explain.py   explain(U, D): verdict, matched entries, membership paths user → group → … → entry
  reach.py     the workspace's user → keys index; audience(D); overshared report; set-level broad flags
  probes.py    stored "U must (not) see D" probes and their checks
  status.py    per-connector permission status (principals resolved / unresolved, documents without ACL, last sync)
  broad.py     broad-entry and sensitivity classification
"""
