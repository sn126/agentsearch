-- Fact layer: document cards, typed facts with provenance, entity
-- aliases, per-tenant extraction settings. See backend/src/agentsearch/facts/.
--
-- Visibility: no row here carries principals. Readers join document (NOT deleted, acl_set visible to the asker,
-- deny wins: acl.visible_clause) and use a card only when doc_card.doc_version = document.version, so an ACL change
-- is one update to document and a new version is "pending" until re-extracted. RLS confines every table to its
-- tenant, as everywhere.

-- One card per document: the latest extracted version's type and extraction status.
CREATE TABLE doc_card (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  doc_type text NOT NULL DEFAULT 'other',
  type_confidence text,  -- high | medium | low
  classifier text,  -- rules | llm:<model>@p<n>
  status text NOT NULL CHECK (status IN ('pending', 'ok', 'skipped', 'unclassified', 'failed')),
  extractor text,  -- rules | rules+gliner | llm:<model>@p<n>+rules
  pipeline text,  -- facts.schemas.pipeline_key(): a differing key means the card is stale (backfill)
  text_hash text,  -- sha256 of the version's text: a new version with the same text carries the facts forward
  error text,
  stats jsonb NOT NULL DEFAULT '{}',
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, doc_id)
);
CREATE INDEX doc_card_type ON doc_card (tenant_id, doc_type, status);

-- One row per extracted value. Provenance: doc id + version, the exact quote and its span in the version's text,
-- the extractor, and whether the value was verified against the quote (verify.py). Unverified values are kept
-- (coverage reports them) but query_documents never uses them for an exact answer.
CREATE TABLE fact (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  doc_type text NOT NULL,
  field text NOT NULL,  -- schema field, or `party` / `signature`
  kind text NOT NULL,  -- party | person | date | money | int | enum | id | text
  ordinal int NOT NULL DEFAULT 0,
  value_text text,
  value_num numeric,
  value_date date,
  currency text,
  qualifier text,  -- party: role; signature: the organisation signed for
  quote text NOT NULL,
  span_start int,
  span_end int,
  verified boolean NOT NULL,
  reason text,  -- why verification failed
  extractor text NOT NULL,
  confidence real NOT NULL DEFAULT 0,
  extra jsonb NOT NULL DEFAULT '{}'  -- signature date/title; disputed + rules_value when extractors disagree
);
CREATE INDEX fact_doc ON fact (tenant_id, doc_id);
CREATE INDEX fact_type_field ON fact (tenant_id, doc_type, field) WHERE verified;
CREATE INDEX fact_party_name ON fact (tenant_id, value_text) WHERE kind = 'party';

-- Organisation name clusters (facts.resolve: normalisation + acronym + token-subset rules, content-independent).
-- Tenant-wide closure for lookup and admin views; queries re-cluster per request over the visible names only.
CREATE TABLE entity_alias (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind text NOT NULL DEFAULT 'org',
  norm text NOT NULL,
  alias text NOT NULL,
  cluster text NOT NULL,
  PRIMARY KEY (tenant_id, kind, norm, alias)
);
CREATE INDEX entity_alias_cluster ON entity_alias (tenant_id, cluster);

-- Per-tenant settings: the organisation's own names (else detected from verified domains / party frequency) and
-- the extraction policy (doc_types that get facts; NULL = every type with a schema).
CREATE TABLE fact_settings (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  self_names text[] NOT NULL DEFAULT '{}',
  policy text[],
  updated_at timestamptz NOT NULL DEFAULT now()
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['doc_card', 'fact', 'entity_alias', 'fact_settings']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO as_app', t);
  END LOOP;
END $$;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO as_app;
