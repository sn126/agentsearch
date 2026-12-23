# agentsearch

Self-hosted AI search and question answering over your company's documents.

- **Answers with citations.** Every claim points at the passage it came from, and a click opens the document there.
- **Exact permissions, including denies.** Access lists are copied from each source, with nested groups and deny
  entries, and are checked in Postgres before any text reaches a model and again before an answer is shown.
  Administrators get no bypass.
- **Counts you can check.** "How many contracts renew in Q3?" is computed from facts extracted from the documents, each
  tied to a quote, instead of being estimated by a model.
- **Runs on your infrastructure.** One Linux host with docker compose, or Kubernetes with Helm. Outbound
  traffic goes only to the sources and the model endpoint you configure; the model can be a local one. No telemetry.

Sources today: file folders, Google Drive, SharePoint Online / OneDrive and Windows file shares (SMB/NTFS). Models:
Claude through the Anthropic API, Amazon Bedrock or Google Vertex AI, or any OpenAI-compatible endpoint, hosted or local.

agentsearch is a project of [sn126, Inc.](https://sn126.com)

## Status

Early, pilot stage. There is no stable release yet, and interfaces and settings may change. The Microsoft connectors
have been tested against fakes, not yet against a live tenant ([details](docs/connectors-microsoft.md)). Try it on data
you can afford to re-index.

## Quick start (development stack)

You need Docker, [uv](https://docs.astral.sh/uv/), Node.js 22 and `make`. The default model provider is a fake one, so this runs without an API key; its answers are placeholders, but search,
permissions and citations are real.

```sh
git clone https://github.com/sn126/agentsearch && cd agentsearch
cp .env.example .env      # on an x86 machine, uncomment TEI_IMAGE in it
make infra-up             # Postgres, Valkey, the embedding and rerank models (first start downloads about 1.3 GB)
make migrate
make dev                  # API on :8180, LLM gateway on :8090, task worker, projector; keep it running
```

In a second terminal, create a workspace and start the web app:

```sh
(cd backend && uv run python -m agentsearch.cli bootstrap --tenant acme --user you@acme.test --groups eng)
cd web && npm install && npm run dev      # http://localhost:3000/signin; sign in with the API key printed above
```

To index something, put a few `.md`, `.pdf` or `.docx` files into `.data/sources/acme/` and add a **Files** connector
in the web app.

For real answers, set `AS_LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY` in `.env` and restart `make dev`. Models are
chosen per stage; `deploy/models.example.toml` shows local and hosted alternatives, `AS_LOCAL_MODELS_ONLY=true` refuses
any model outside your boundary, and `uv run python -m agentsearch.cli model routes` prints the result.

For a real installation, see [docs/install.md](docs/install.md).

## How it works

| Part | What it does |
|---|---|
| `backend/` | API, LLM gateway with budgets, task worker (agent runs, syncs, schedules) and index projector. Python |
| `connectors/` | One subprocess per source, speaking NDJSON over stdio. Reads documents and their permissions |
| `web/` | The web app and admin console. Next.js |
| `deploy/` | Compose files, Helm chart, signed offline bundle, backup and restore |
| `evals/` | Synthetic company corpora, questions, permission-leak cases and the recorded baselines |

Postgres holds everything of record: documents, access lists, facts, runs, the audit log, the task queue and, by
default, the search index (pgvector plus full text). OpenSearch is an optional index for larger installs.

## Documentation

- [Install](docs/install.md) and [operate](docs/operations.md)
- [Administration](docs/administration.md): workspaces, members, connectors, budgets, service accounts, single sign-on
- [Workspace setup checklist](docs/pilot-setup.md)
- [Security design](docs/security.md) and [data lifecycle](docs/data-lifecycle.md)
- [Microsoft connectors](docs/connectors-microsoft.md) and [Google setup](docs/google-setup.md)
- [Search index](docs/chunk-index.md) and [chat fast path](docs/fast-path.md)
- API: `/docs` and `/openapi.json` on a running server, `/llms.txt` for agents

## Tests

| Command | What runs | Needs |
|---|---|---|
| `make lint` | Ruff on the backend and connectors | uv |
| `make ci` | Everything CI runs, with its own throwaway infrastructure and no model calls | Docker, uv, Node.js; Helm for the chart checks |
| `make test` | Backend unit and integration tests on the development stack | `make infra-up`; stop `make dev` first |
| `make e2e` | Acceptance test over HTTP (calls the configured model) | `make dev` running |
| `make evals` | Evaluation harness, gated against `evals/baseline.json` (calls the configured model) | `make dev` running |

## Security

Please report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Licence

The core is licensed under the [Apache License 2.0](LICENSE). The directories `backend/src/agentsearch/ee` and
`backend/tests/ee` (SCIM provisioning, cloud key-management plugins, SIEM export) are **not** covered by it: they are under
a separate [commercial licence](backend/src/agentsearch/ee/LICENSE) from sn126, Inc. The core runs without them. See
[NOTICE](NOTICE).
