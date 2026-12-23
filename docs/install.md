# Installing agentsearch

For the customer's platform team. Two targets, rendered from the same images and settings:

- **Kubernetes** with the Helm chart `deploy/helm/agentsearch` (AKS, EKS, GKE, OpenShift-like clusters, k3s/RKE2).
- **A single Linux host** with docker compose, `deploy/prod/compose.yaml`.

Both install from the **signed offline bundle** (one archive: images, model weights, Helm chart, SBOM), so nothing is
downloaded from the internet at install or run time. Day-2 operations (upgrades, backups, key rotation, alerts) are
in [operations.md](operations.md); the security design is in [security.md](security.md).

`agentsearch <command>` below means `python -m agentsearch.cli <command>` inside a backend container
(`kubectl exec deploy/<release>-agentsearch-api -- ...` or `docker compose exec api ...`).

## 1. The offline bundle

`agentsearch-<version>-<arch>.tar.zst`, built with [Hauler](https://github.com/hauler-dev/hauler) (Apache-2.0), plus
three files next to it:

| File | What |
|---|---|
| `agentsearch-<version>-<arch>.tar.zst` | Hauler store: every container image (ours and third-party, one architecture), the `agentsearch-models` image with the model weights, the Helm chart `agentsearch-<version>.tgz`, `sbom.cdx.json` (CycloneDX 1.6), `images.txt` (every image with its digest) |
| `….tar.zst.sigstore.json` | cosign signature bundle of the archive |
| `SHA256SUMS` | checksums of the files above |
| `cosign.pub` | the vendor's public signing key (also published out of band: compare it before trusting it) |

The bundle verified so far is arm64 (1.54 GB); an amd64 bundle is not built yet (`build.sh --platform linux/amd64`). Image references in the chart default to tags; `images.txt` records the digests and the chart accepts digests. The SBOM has no operating-system package list.

Every image in the store is also signed with the same key (cosign signatures travel with the images when the store
is copied to your registry).

### 1.1 Verify before anything else

Tools on the transfer host: `cosign` (Apache-2.0) and `hauler`. No network access is needed for verification: the
signatures are made with a key file and are not in a public transparency log.

```sh
sha256sum -c SHA256SUMS
cosign verify-blob --key cosign.pub --bundle agentsearch-<version>-<arch>.tar.zst.sigstore.json \
  --insecure-ignore-tlog=true agentsearch-<version>-<arch>.tar.zst
# -> Verified OK
```

Or run `deploy/bundle/verify.sh <bundle-dir>` from the source tree, which does both and also checks every image
signature once the images are in a registry (section 1.3).

### 1.2 What is in it

```sh
hauler store load --filename agentsearch-<version>-<arch>.tar.zst --store ./store
hauler store info --store ./store
hauler store extract --store ./store hauler/sbom.cdx.json:<version>    # the SBOM
hauler store extract --store ./store hauler/agentsearch:<version>      # the chart (.tgz)
```

### 1.3 Push the images into your registry

```sh
hauler store copy --store ./store registry://registry.corp.example/agentsearch     # ACR, Harbor, Artifactory, ...
deploy/bundle/verify.sh --registry registry.corp.example/agentsearch <bundle-dir>  # cosign verify of every image
```

The images keep their paths below the registry prefix (`ghcr.io/huggingface/text-embeddings-inference:cpu-1.9`
becomes `registry.corp.example/agentsearch/huggingface/text-embeddings-inference:cpu-1.9`), which is what the
chart's `global.imageRegistry` expects. Without a registry (single host): `hauler store serve registry --store ./store`
serves the store on `localhost:5000` for `docker compose pull`.

## 2. Kubernetes (Helm)

Requirements: Kubernetes ≥ 1.29, a CNI that enforces NetworkPolicy (Azure CNI/Cilium, Calico, kube-router in k3s),
a default StorageClass, an ingress controller. Namespace with the **restricted** Pod Security Standard:

```sh
kubectl create namespace agentsearch
kubectl label namespace agentsearch pod-security.kubernetes.io/enforce=restricted
```

### 2.1 Secrets (create them yourself; never in a values file)

The chart reads one Secret (`secrets.existingSecret`) with these keys; generate every value on a trusted host and
never echo it:

| Key | Needed | Notes |
|---|---|---|
| `AS_GATEWAY_INTERNAL_TOKEN` | always | `openssl rand -hex 32` |
| `AS_ADMIN_TOKEN` | optional | operator API (`/v1/operator/*`); unset = 404 |
| `AS_PG_APP_PASSWORD`, `AS_PG_SYSTEM_PASSWORD` | always (unless `database.external.urlsFromSecret`) | `openssl rand -hex 24`: they go into URLs |
| `AS_PG_SUPERUSER_PASSWORD` | bundled Postgres | |
| `AS_DATABASE_URL`, `AS_SYSTEM_DATABASE_URL` | with `urlsFromSecret` | full URLs |
| `ANTHROPIC_API_KEY`, `AZURE_OPENAI_API_KEY`, `VLLM_API_KEY`, … | per model endpoint | mounted into the **gateway only** |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET` | Key Vault KEK | list them in `kek.credentialKeys` |

```sh
kubectl -n agentsearch create secret generic agentsearch \
  --from-literal=AS_GATEWAY_INTERNAL_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=AS_ADMIN_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=AS_PG_APP_PASSWORD="$(openssl rand -hex 24)" \
  --from-literal=AS_PG_SYSTEM_PASSWORD="$(openssl rand -hex 24)" \
  --from-literal=AS_PG_SUPERUSER_PASSWORD="$(openssl rand -hex 24)"
```

External Secrets Operator: `secrets.externalSecret.enabled=true` renders an `ExternalSecret` (as a pre-install hook,
so the migration job can read the result) from your `SecretStore`, e.g. Azure Key Vault.

### 2.2 Key-encryption key

Connector and SSO secrets are envelope-encrypted under a KEK (docs/security.md §1). Either:

- **Local keyset file** (core). Generate once, offline, and store it in a Secret:
  ```sh
  docker run --rm -u 10001 -v "$PWD:/out" <registry>/agentsearch-backend:<version> \
    python -m agentsearch.cli keys kek-generate --out /out/kek.json
  kubectl -n agentsearch create secret generic agentsearch-kek --from-file=kek.json && shred -u kek.json
  ```
  then `kek.existingSecret=agentsearch-kek`. The pods mount it read-only. **Custody:** the KEK and the database dumps
  must be kept apart (different store, different people); either alone is useless, both together expose every
  stored connector and SSO secret.
- **KMS URI** (ee plugins): `kek.uri=azure-kv://<vault>.vault.azure.net/keys/<name>`, `aws-kms://…`, `gcp-kms://…`,
  `openbao://…`, `pkcs11:…` with the credentials in the Secret (`kek.credentialKeys`). The key never leaves the KMS.

### 2.3 Postgres

- **Bundled** (default, pilots): a StatefulSet running `agentsearch-postgres:17` (pgvector + pg_textsearch). Back it
  up (operations.md).
- **External** (production): Postgres ≥ 17. The chart creates no roles here: before the first install the
  provider's admin role runs the setup SQL of [security.md §7](security.md#7-database-roles-and-row-level-security)
  (also shipped as `deploy/helm/agentsearch/files/managed-postgres-setup.sql`):
  ```sql
  CREATE ROLE as_system LOGIN PASSWORD '<AS_PG_SYSTEM_PASSWORD>';   -- no BYPASSRLS: not needed (system_all policies)
  CREATE ROLE as_app LOGIN PASSWORD '<AS_PG_APP_PASSWORD>';
  GRANT as_system TO CURRENT_USER;                                  -- PG16+: to hand ownership to as_system
  CREATE DATABASE agentsearch OWNER as_system;
  \c agentsearch
  ALTER SCHEMA public OWNER TO as_system;
  CREATE EXTENSION IF NOT EXISTS vector;        -- Azure: allow-list VECTOR in azure.extensions first
  CREATE EXTENSION IF NOT EXISTS pg_trgm;
  -- optional, where offered (Cloud SQL, AlloyDB): CREATE EXTENSION IF NOT EXISTS pg_textsearch;
  ```
  **Never `GRANT as_system TO as_app`** (or to any role the app uses): api, worker and projector refuse to start if
  `as_app` can become `as_system`, or if a forced-RLS table lacks its `system_all` policy. The migration job
  (as `as_system`) runs before them and creates the policies. Then set `database.bundled.enabled=false`,
  `database.external.host`, `database.sslmode=verify-full` and `database.caConfigMap` (a ConfigMap with the
  provider's root CA as `ca.crt`), and the server's private-endpoint CIDR in `database.external.cidrs` (egress).

### 2.4 Install

```sh
helm install as agentsearch-<version>.tgz -n agentsearch \
  -f values-microsoft.yaml \            # or values-airgap.yaml, or neither
  -f my-values.yaml                     # registry, host, secrets names, endpoints
```

Order of events: the migration Job runs `agentsearch migrate` (before install with external Postgres, right after it
with the bundled one); api, gateway, worker and projector wait in an init container until every migration of their
image is applied; TEI pods copy their model weights from the `agentsearch-models` image (no download). Then:

```sh
kubectl -n agentsearch get pods
kubectl -n agentsearch exec deploy/as-agentsearch-api -- python -m agentsearch.cli bootstrap \
  --tenant <workspace> --user <admin-email>        # prints the first admin API key once
kubectl -n agentsearch exec deploy/as-agentsearch-gateway -- python -m agentsearch.cli model routes
```

### 2.5 Network isolation

`networkPolicy.enabled=true` (default) denies all ingress and egress for every pod of the release, then allows:
cluster DNS; each internal hop from the components that use it (only backend pods reach Postgres, Valkey, OpenSearch
and the gateway; only api, worker and projector reach TEI); web and api from `networkPolicy.ingressFrom` (your
ingress controller); the external database CIDRs; the model endpoints, **from the gateway only**
(`networkPolicy.egress.modelEndpoints`); and what you list per component in `networkPolicy.egress.extra` (IdP and
KMS for api; connector sources, IdP directory pulls, KMS, SIEM and the alert webhook for worker; the monitor
webhooks for projector). Kubernetes NetworkPolicy matches IPs, not host names: for SaaS endpoints without a private
endpoint (login.microsoftonline.com, graph.microsoft.com) route egress through your FQDN-filtering firewall or proxy
and allow that, or use your CNI's FQDN policies (Cilium `toFQDNs`).

### 2.6 Profiles

| File | For |
|---|---|
| `values-microsoft.yaml` | AKS + Azure Database for PostgreSQL Flexible Server (verify-full TLS) + Azure OpenAI through a private endpoint + Key Vault KEK, AKS app-routing ingress, Azure Files for the shared data volume, HPA on api and web |
| `values-airgap.yaml` | no egress at all: models only from an in-cluster vLLM/SGLang/Ollama (`local_models_only`), weights from the bundle |

TEI on GPU: `tei.variant=gpu` (CUDA image, `nvidia.com/gpu: 1`, `tei.gpu.nodeSelector/tolerations`). Not tested yet, and the bundle ships ONNX weights only (the GPU image needs safetensors). The optional
bge-reranker-base server: `tei.rerank.enabled=true` (without it both rerank roles use MiniLM). OpenSearch (scale
profile): `opensearch.enabled=true`, or `opensearch.external.url`.

## 3. Single host (docker compose)

A Linux host with Docker Engine ≥ 24 and compose v2.24+, 4 vCPU and 8 GB RAM minimum.

```sh
# as root
install -d -m 700 /etc/agentsearch && install -d -m 755 /var/lib/agentsearch
install -d -m 750 -o 10001 -g 10001 /var/lib/agentsearch/objects /var/lib/agentsearch/sources
cp deploy/prod/agentsearch.env.example /etc/agentsearch/agentsearch.env && chmod 600 /etc/agentsearch/agentsearch.env
# fill in every secret on the host (openssl rand -hex 24/32), AS_PUBLIC_URL, AS_IMAGE_TAG=<version>, AS_REGISTRY

# images: from the bundle, served locally while you pull
hauler store load --filename agentsearch-<version>-amd64.tar.zst --store /var/lib/agentsearch/bundle
hauler store serve registry --store /var/lib/agentsearch/bundle --port 5000 &   # AS_REGISTRY=localhost:5000/
docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml pull
docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml --profile setup run --rm models

# KEK (before the first `up`)
docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml run --rm --no-deps \
  -v /etc/agentsearch:/out --user 0 api sh -c 'python -m agentsearch.cli keys kek-generate --out /out/kek.json && chown 10001 /out/kek.json && chmod 400 /out/kek.json'

docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml up -d postgres
docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml run --rm api python -m agentsearch.cli migrate
docker compose --env-file /etc/agentsearch/agentsearch.env -f deploy/prod/compose.yaml up -d --wait
```

Then the systemd units (`deploy/prod/agentsearch.service`, backup service and timer), as in operations.md, "Systemd units".
Options in the env file: `COMPOSE_PROFILES=edge` (one origin on port 8080 through Caddy), `opensearch`,
`rerank-base`; `COMPOSE_FILE=…:deploy/prod/compose.external-db.yaml` with `AS_DATABASE_URL`/`AS_SYSTEM_DATABASE_URL`
for an external Postgres.

## 4. After install

- Sign-in: configure OIDC per workspace (Settings → Single sign-on, and "Single sign-on" in the README).
- Models: `agentsearch model doctor --model <id> --save` against each configured model.
- Backups: operations.md, "Backup and restore". Do a scratch restore the first week.
- Upgrades: operations.md, "Upgrade". Upgrades are tested from the previous release with data.

## Known limits

- The API reference pages (`/docs`, `/redoc`) load their scripts and fonts from public CDNs and do not render
  air-gapped; `/openapi.json` works.
- Monitor webhooks are POSTed to any URL a user saves: only the projector's egress policy limits them.
- Azure Key Vault KEK uses client credentials (no workload identity yet).
