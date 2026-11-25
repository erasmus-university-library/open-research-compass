# Open Research Compass

A multi-service AI agent that lets users query a [Pure](https://pure.eur.nl/) research information system (CRIS) dataset in natural language. Users can identify domain experts, search publications by topic, create author profiles, and run ad-hoc analytics against the underlying Postgres database.

## Architecture

```
User ──► Frontend (Next.js, :3000; SAML sign-in via Microsoft Entra ID)
           └──► Agent API (FastAPI/ADK, :8000)
                  ├── expansion_agent  (LiteLLM → Azure AI Mistral)
                  └── MCP Toolset ──► MCP Server (FastMCP SSE, :9000)
                                        ├── Postgres (pgvector + full-text search)
                                        └── Embedding Service (:8080)
                                              └── BAAI/bge-m3

Pure API ──► Sync job (cron) ──► Postgres        keeps the database current; embeds new records
                  └──────────► Embedding Service
```

### Services

| Service | Path | Port | Description |
|---|---|---|---|
| `agent` | `services/agent/backend_agent.py` | 8000 | FastAPI + Google ADK root agent, AG-UI protocol |
| `mcp` | `services/mcp/mcp_server.py` | 9000 | FastMCP SSE server — Postgres/pgvector tools exposed to the agent |
| `postgres` | — | 5432 | Postgres (`pgvector/pgvector` image) with the `pgvector` extension |
| `embeddings` | `services/embeddings/embedding_service.py` | 8080 | FastAPI service serving `BAAI/bge-m3` embeddings |
| `frontend` | `ui/` | 3000 | Next.js chat UI |
| `sync` | `services/sync/` | — | Cron job: builds the database from the Pure API when it is empty, then adds new/changed records and their embeddings on a schedule |

### Agent logic (`services/agent/agent.py`)

The root agent (Mistral via Azure AI) dispatches to five workflows:

| Query type | Workflow |
|---|---|
| **Expert identification** | `expansion_agent` → `get_author_stats` |
| **Topic / concept / method** | `expansion_agent` → `search_hybrid` |
| **Person / author** | `search_authors` → profile synthesis |
| **Similarity** | `most_similar` (vector search) |
| **Open-ended analytics** | `get_schema` → `summarize_table` → `execute_query` |

### MCP tools (`services/mcp/mcp_server.py`)

| Tool | Description |
|---|---|
| `search_hybrid` | Hybrid search: full-text keyword filter (`websearch_to_tsquery`) + cosine similarity re-ranking (returns documents) |
| `get_author_stats` | Rank authors by semantic relevance: full-text keyword filter + sum of cosine similarity scores across matching papers |
| `search_authors` | Retrieve all publications for a named author |
| `most_similar` | Cosine similarity vector search (pgvector) |
| `get_faculties` | Return all faculty names present in the DB (used to validate `faculty_name` filters) |
| `get_schema` | Return full DB schema |
| `summarize_table` | Per-column statistics: row count, distinct count, null %, min/max, and (for numeric columns) avg/stddev/quartiles |
| `execute_query` | Read-only SQL SELECT execution |

## Database schema

Populated by the `sync` service (from the Pure API or an NDJSON export, see [Step 3](#step-3--build-the-database)), or by `data/build_postgres.py` from a JSONL file.

| Table | Key columns |
|---|---|
| `documents` | `id`, `issued`, `title`, `language`, `type`, `doi`, `abstract`, generated `search_vector tsvector` |
| `authors` | `uuid`, `name`, `faculty_name`, `orcid`. `faculty_name` is the author's current faculty from their Pure staff profile, or `External` when they have none |
| `document_authors` | `document_id`, `author_uuid` |
| `document_embeddings` | `document_id`, `embedding vector(N)` (HNSW index, [`pgvector`](https://github.com/pgvector/pgvector)) |
| `sync_state` | `key`, `value`: the sync service's watermark and load progress (only present when `sync` has run) |

Full-text search via a generated `tsvector` column + GIN index on `documents(title, abstract)`, queried with `websearch_to_tsquery`.  
Vector search via `pgvector`'s HNSW index (cosine distance).

## What is not included

| Item | Notes |
|---|---|
| **Source data** | The publication and author data comes from [Pure](https://pure.eur.nl/), the Erasmus University research information system. The actual export is not part of this repository. See [Data](#data) below for the expected format and a sample dataset you can use to get started. |
| **Credentials** | No API keys, `.env` files, or Azure/cloud credentials are committed. Copy `.env.example` to `.env` and fill in your own values before running. |
| **Pre-built database** | The Postgres database is not shipped with this repo. `docker compose` starts an empty Postgres instance; you populate it with the `sync` service or `build_postgres.py`. |

## Data

The database is built from a [Pure](https://pure.eur.nl/) research-information-system export converted to JSONL format. **The source data is not included in this repository.**

To use this project you need to supply your own data in the expected JSONL format. See [data/DATA_FORMAT.md](data/DATA_FORMAT.md) for the full field reference and a minimal example, and [data/sample_data.jsonl](data/sample_data.jsonl) for 12 synthetic records you can use to verify the setup end-to-end before connecting real data.

If you are working with a Pure instance, export your publications via the Pure API or reporting module, transform the records to the JSONL schema described in DATA_FORMAT.md, and then run `build_postgres.py` as described below.

**Migrating from an older DuckDB-based export:** if you have an `academic.duckdb` file from a previous version of this project, convert it back to JSONL first:

```bash
python data/export_duckdb_to_jsonl.py --db academic.duckdb --output export.jsonl
python data/build_postgres.py --input export.jsonl
```

## Local setup — step by step

### Before you start

You need two things that are not included in this repository:

1. **[Docker Desktop](https://www.docker.com/products/docker-desktop/)**  download and install it for your operating system (Mac, Windows, or Linux). Docker Desktop includes Docker Compose and runs all the services for you without needing to install Python, Node.js, or anything else manually.
2. **An LLM API key** the agent requires a language model that supports tool calling. The default configuration uses Azure AI (Mistral), but any provider supported by [LiteLLM](https://docs.litellm.ai/docs/providers) works (OpenAI, OpenRouter, Google Vertex, a local Ollama instance, etc.).

---

### Step 1 — Clone the repository

```bash
git clone https://github.com/erasmus-university-library/open-research-compass
cd open-research-compass
```

---

### Step 2 — Configure your API credentials

Copy the example environment file and open it in a text editor:

```bash
cp .env.example .env
```

The file looks like this. Fill in your own values:

```bash
# Azure AI credentials (required if using Azure AI)
AZURE_AI_API_KEY=your-key-here
AZURE_AI_API_BASE=https://your-endpoint.services.ai.azure.com/models

# Model (optional, change if using a different provider)
MODEL_NAME=azure_ai/Mistral-Large-3

# Web login: SAML2 against a Microsoft Entra ID enterprise application
AUTH_SECRET=change-me-to-a-long-random-string
APP_BASE_URL=http://localhost:3000
SAML_ENTRY_POINT=https://login.microsoftonline.com/<tenant-id>/saml2
SAML_IDP_ISSUER=https://sts.windows.net/<tenant-id>/
SAML_IDP_CERT=<Entra signing certificate, Base64, single line>
```

See [`.env.example`](.env.example) for the complete list (including the optional Pure sync and tenant/group restrictions) and [deploy/helm/README.md](deploy/helm/README.md#microsoft-entra-sso-setup) for how to create the Entra enterprise application and find these values.

**Using a different LLM provider?** Set `MODEL_NAME` to the [LiteLLM model string](https://docs.litellm.ai/docs/providers) for your provider and add that provider's key instead. For example:

| Provider | `MODEL_NAME` value | Key to add to `.env` |
|---|---|---|
| OpenAI | `openai/gpt-4o` | `OPENAI_API_KEY=sk-...` |
| OpenRouter | `openrouter/google/gemini-2.0-flash-001` | `OPENROUTER_API_KEY=sk-...` |
| Azure AI | `azure_ai/Mistral-Large-3` | `AZURE_AI_API_KEY` + `AZURE_AI_API_BASE` |
| Ollama (local) | `ollama/llama3.1` | *(no key needed)* |

The model must support tool/function calling.

---

### Step 3 — Build the database

The database is not included. You need to build it from your own data, or use the provided sample to test first. Either way, Postgres needs to be running first:

```bash
docker compose -f deploy/docker-compose.yml --env-file .env up -d postgres
```

This starts Postgres with the `pgvector` extension available (the `vector` extension itself is created automatically by `build_postgres.py`).

**Option A: use the sample data (quickest way to verify everything works)**

```bash
pip install -r data/requirements.txt
PGHOST=localhost PGPORT=5432 PGDATABASE=academic PGUSER=academic PGPASSWORD=academic \
  python data/build_postgres.py --input data/sample_data.jsonl
```

(These connection values match the compose defaults — override them consistently if you changed `POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD` in `.env`.) The embedding step downloads a ~570 MB model (`BAAI/bge-m3`) on first run and takes a few minutes.

**Option B: use your own Pure export**

Export your publications from [Pure](https://pure.eur.nl/) (via the API or reporting module), convert the records to the JSONL format described in [data/DATA_FORMAT.md](data/DATA_FORMAT.md), then run:

```bash
pip install -r data/requirements.txt
PGHOST=localhost PGPORT=5432 PGDATABASE=academic PGUSER=academic PGPASSWORD=academic \
  python data/build_postgres.py --input your_export.jsonl
```

**Option C: let the sync service load and maintain it from the Pure API**

`services/sync` talks to the Pure API directly (no JSONL step). On each run it:

1. creates the database if it does not exist;
2. if `documents` is empty (or a previous full load was interrupted), loads every research output, resuming where it stopped; otherwise loads only records modified since the last run;
3. embeds any documents that have no embedding yet (new, changed, or left over) through the `embeddings` service.

It is idempotent: records are upserted by id and author links are replaced, so re-running never duplicates anything. Add `PURE_API_KEY` (and optionally `PURE_URL`) to `.env`, then:

```bash
docker compose -f deploy/docker-compose.yml --env-file .env --profile sync up -d
docker compose -f deploy/docker-compose.yml logs -f sync
```

The container runs once at start-up and then on a cron schedule (daily 03:00 UTC by default; export `SYNC_SCHEDULE="<cron>"` to change it). On AKS the same image runs as a Kubernetes CronJob, see [deploy/helm/README.md](deploy/helm/README.md). Search works as soon as documents are loaded; semantic search covers a document once its embedding exists. Loading the full EUR dataset (~265k outputs) takes about 20–30 minutes, but embedding it on a CPU-only embeddings service takes many hours (about 4 seconds per abstract on 2 cores). For the first load, prefer [Option D](#step-3--build-the-database): embed on a GPU machine and move the database. The nightly run only embeds what changed, which is small. It resumes if interrupted, and `SYNC_EMBED_MAX_PER_RUN` caps how much one run embeds.

**Option D: import an existing Pure export (NDJSON) and embed it locally**

If you already have a full export from `pure_export.py` (NDJSON), the sync service can load it directly. This also embeds on your own machine, which is much faster than the CPU embedding pod (about 15 minutes for ~265k records on an Apple-silicon GPU, versus hours on CPU):

```bash
# 1. run the embeddings service locally (uses the GPU when available)
cd services/embeddings && PYTHONPATH=../agent uvicorn embedding_service:app --port 8090

# 2. load the export and embed it (--watermark = a little BEFORE the export started)
POSTGRES_DSN=postgresql://academic:academic@localhost:5432/academic \
EMBEDDING_SERVICE_URL=http://localhost:8090 \
  python services/sync/sync.py --import-ndjson pure_publications.ndjson \
    --watermark 2026-11-24T10:48:00+01:00
```

The import records the watermark in `sync_state`, so later sync runs (local or on AKS) only fetch records modified after it. If embedding is interrupted, finish it with `python services/sync/sync.py --embed-only`. To move the result to another Postgres (for example Azure), `pg_dump -Fc` / `pg_restore` the database; `sync_state` travels with it.

> **Adding new records later:** re-run the script with a JSONL file containing only the new records. The search and vector indexes are rebuilt automatically. (`build_postgres.py` does not deduplicate, so do not re-submit records already in the database; the `sync` service has no such limitation.) If in doubt, drop the Postgres volume (`docker compose -f deploy/docker-compose.yml down -v`) and rebuild from scratch.

---

### Step 4 — Start the application

```bash
docker-compose -f deploy/docker-compose.yml --env-file .env up --build
```

Docker will build and start Postgres plus the four application services. The first build takes several minutes. On subsequent runs it is much faster.

The embeddings service loads the model on first start. Allow around 2 minutes before the app is fully ready.

Open [http://localhost:3000](http://localhost:3000) in your browser and sign in through your Microsoft Entra ID tenant (SAML). For purely local testing you need an IdP that speaks SAML; `docker compose --profile local-idp` starts a Keycloak service if you provide a realm export at `deploy/keycloak/entra-sim-realm.json` (not committed).

---

### Environment variable reference

Variables are read from `.env` by docker compose and the `deploy/*.sh` scripts (the UI also reads `ui/.env.local` when run outside Docker). On AKS the same settings are Helm values, see [deploy/helm/README.md](deploy/helm/README.md). Entries marked *internal* are wired up for you in compose and Helm; you only set them when running a service by hand.

**Model and agent**

| Variable | Required | Default | Description |
|---|---|---|---|
| `AZURE_AI_API_KEY` | if using Azure AI | — | Azure AI API key |
| `AZURE_AI_API_BASE` | if using Azure AI | — | Azure AI endpoint URL |
| `MODEL_NAME` | no | `azure_ai/Mistral-Large-3` | LiteLLM model string for the agent. (The compose file's own fallback, used only if the variable is unset, is `azure_ai/mistral-small-2503`; `.env.example` sets it explicitly.) |
| `MCP_URL` | internal | `http://mcp:9000/sse` | Where the agent reaches the MCP server |
| `MCP_PORT` | internal | `9000` | Port the MCP server listens on |
| `AGENT_URL` | internal | `http://agent:8000/` | Where the frontend reaches the agent |

**Database and embeddings**

| Variable | Required | Default | Description |
|---|---|---|---|
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | no | `academic` / `academic` / `academic` | Credentials for the compose `postgres` service; the `mcp` and `sync` connection strings are built from them |
| `POSTGRES_DSN` | internal | derived from the above | Connection string `mcp` and `sync` use (`postgresql://user:pass@host:5432/db`). Set it directly only when running them outside docker compose |
| `EMBEDDING_MODEL` | no | `BAAI/bge-m3` | Embedding model for the embeddings service and `build_postgres.py`. Changing it changes the vector size, so all embeddings must be rebuilt |
| `EMBEDDING_SERVICE_URL` | internal | `http://embeddings:8080` | Where `mcp` and `sync` reach the embeddings service |
| `EMBED_DTYPE` | no | `auto` | Embeddings service precision: `auto` (fp16 only on GPU/MPS, fp32 on CPU), `fp32`, or `fp16`. fp16 on a CPU is about 5x slower |
| `EMBED_BATCH_CHUNK` | no | `4` | Documents per forward pass inside `/embed_batch`, so bulk requests cannot starve search queries |

**Sign-in (Microsoft Entra ID, SAML2)**

| Variable | Required | Default | Description |
|---|---|---|---|
| `AUTH_SECRET` | yes | — | Secret used to sign session cookies — use a long random string |
| `APP_BASE_URL` | yes | `http://localhost:3000` | Public URL of the app; must match the Entra Reply URL host (HTTPS in production) |
| `SAML_ENTRY_POINT` | yes | — | Entra "Login URL" |
| `SAML_IDP_ISSUER` | yes | — | Entra "Microsoft Entra Identifier" |
| `SAML_IDP_CERT` | yes | — | Entra signing certificate, Base64, one line, without BEGIN/END lines |
| `SAML_SP_ENTITY_ID` | no | `APP_BASE_URL` | Entra "Identifier (Entity ID)" |
| `SAML_TENANT_ID` | no | — | Reject assertions from other Entra tenants |
| `SAML_ALLOWED_GROUPS` | no | — | Comma-separated Entra group object IDs allowed to sign in |

**Pure sync (`services/sync`)**

| Variable | Required | Default | Description |
|---|---|---|---|
| `PURE_API_KEY` | for `sync` | — | Pure API key (sent as the `api-key` header). Keep it out of the repo |
| `PURE_URL` | no | `https://pure.eur.nl/ws/api` | Pure API base URL |
| `SYNC_SCHEDULE` | no | `0 3 * * *` | Cron schedule for the compose `sync` service (export it in your shell, not `.env`) |
| `SYNC_EMBED_MAX_PER_RUN` | no | `0` (all) in compose, `500` on AKS | Cap on documents embedded per run; the rest carries over |
| `SYNC_EMBED_BATCH` | no | `4` in compose and AKS (`32` if unset) | Documents per embeddings request. Keep small on a CPU embeddings service |
| `SYNC_EMBED_MAX_CHARS` | no | `8000` | Cut very long title+abstract text before embedding (`0` = no limit) |
| `SYNC_EMBED_TIMEOUT` | no | `300` | Seconds to wait for one embeddings request (a timeout is not retried) |
| `SYNC_PAGE_SIZE` | no | `1000` | Records per Pure API page (Pure allows at most 1000) |
| `SYNC_OVERLAP_MINUTES` | no | `60` | The incremental load re-reads this much before the stored watermark |
| `SYNC_INITIAL_LOOKBACK_DAYS` | no | `30` | First incremental run against a database that has data but no watermark |
| `SYNC_MAINTENANCE_WORK_MEM` | no | `1GB` | Postgres memory for building the HNSW index; the whole graph (about 1.5 GB for 265k vectors) must fit or the build slows to a crawl |

## Kubernetes / AKS deployment

See [deploy/helm/README.md](deploy/helm/README.md) for the full Helm chart reference and the `deploy-aks.sh` one-shot provisioning script.

The chart deploys the five services against an Azure Database for PostgreSQL Flexible Server (or an in-cluster Postgres), configures Microsoft Entra SAML sign-in, and can optionally add the Pure sync CronJob. Each is documented in the Helm README: [Microsoft Entra SSO setup](deploy/helm/README.md#microsoft-entra-sso-setup) and [Pure sync (CronJob)](deploy/helm/README.md#pure-sync-cronjob).

Quick start:

```bash
./deploy/deploy-aks.sh   # provisions ACR, AKS, storage, and installs the Helm chart
```
