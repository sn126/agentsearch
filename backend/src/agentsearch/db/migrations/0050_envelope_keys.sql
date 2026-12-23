-- Application envelope encryption (crypto/envelope.py). Each tenant has one Tink AEAD
-- keyset (its data keys, DEKs), stored only in wrapped form: encrypted by a key-encryption key (KEK) from a KMS
-- plugin (crypto/kms.py), with the tenant id as associated data so a wrapped keyset cannot be moved to another
-- tenant. `kek_uri` names the KEK that wrapped it (rewrap moves every row to the current KEK). Deleting a row
-- crypto-shreds every secret of that tenant. Read and written only by the system role (no as_app grant, no RLS).
CREATE TABLE tenant_keyset (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  wrapped_keyset bytea NOT NULL,
  kek_uri text NOT NULL,
  primary_key_id bigint NOT NULL,
  key_count int NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  rotated_at timestamptz NULL,
  rewrapped_at timestamptz NULL
);
CREATE INDEX tenant_keyset_kek_idx ON tenant_keyset (kek_uri);
