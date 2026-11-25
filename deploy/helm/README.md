# Helm Chart — duck-agent

Deploys the full Open Research Compass stack to a Kubernetes cluster (tested on AKS).

## Prerequisites

| Tool | Version |
|---|---|
| [Helm](https://helm.sh/docs/intro/install/) | 3.x |
| [kubectl](https://kubernetes.io/docs/tasks/tools/) | 1.28+ |
| A running Kubernetes cluster with the Azure Files CSI driver enabled (included by default on AKS 1.21+) |

## Quick start (automated)

The `deploy-aks.sh` script at the repo root provisions all Azure infrastructure and installs the chart in one step:

```bash
# From the repo root
./deploy-aks.sh
```

It reads `AZURE_AI_API_KEY` and `AZURE_AI_API_BASE` from `.env` or prompts for them interactively. See [deploy-aks.sh](#deploy-akssh) below for what it does.

## Manual install

If your cluster and Azure storage already exist, install directly with Helm:

```bash
helm upgrade --install duck-agent ./helm/duck-agent \
  --namespace duck-agent \
  --create-namespace \
  --set image.registry=<acr-name>.azurecr.io \
  --set azureAiApiKey=<your-azure-ai-api-key> \
  --set azureAiApiBase=<your-azure-ai-endpoint> \
  --set modelName=azure_ai/Mistral-Large-3 \
  --set storage.accountName=<storage-account-name> \
  --set storage.accountKey=<storage-account-key> \
  --set postgres.password=<postgres-password> \
  --wait \
  --timeout 10m
```

`--wait` blocks until all pods pass their readiness probes. The embeddings service loads a ~570 MB model on startup, so allow up to 10 minutes on first deploy.

## Configuration reference

All values live in [duck-agent/values.yaml](duck-agent/values.yaml). The four values below have no defaults and **must** be supplied at install time — never commit them.

| Value | Required | Description |
|---|---|---|
| `image.registry` | Yes | Container registry hostname, e.g. `duckagentacr.azurecr.io` |
| `azureAiApiKey` | Yes | Azure AI API key |
| `azureAiApiBase` | Yes | Azure AI endpoint URL, e.g. `https://your-endpoint.services.ai.azure.com/models` |
| `modelName` | No (has a default) | Model identifier, e.g. `azure_ai/Mistral-Large-3` |
| `storage.accountName` | Yes | Azure Storage account name (used for the model-cache share) |
| `storage.accountKey` | Yes | Azure Storage account key (used to mount Azure Files shares) |
| `postgres.password` | Yes | Postgres password (in-cluster instance, or the Azure Flexible Server admin password) |
| `postgres.host` | No | FQDN of an Azure Database for PostgreSQL Flexible Server. When set, the in-cluster Postgres pod/PVC/service are not created and the DSN uses `sslmode=require`. `deploy-aks.sh` sets this |

The remaining values have sensible defaults but can be overridden:

### Images

| Value | Default | Description |
|---|---|---|
| `image.pullPolicy` | `IfNotPresent` | Kubernetes image pull policy |
| `image.pullSecret` | `""` | Name of an existing `imagePullSecret` to attach to all pods. Leave empty when using AKS managed identity with `--attach-acr` (the default in `deploy-aks.sh`). Set this when deploying to a non-AKS cluster or when the managed identity attachment is not configured. |
| `embeddings.image.repository` | `embeddings` | Image name (appended to `image.registry`) |
| `embeddings.image.tag` | `latest` | Image tag |
| `mcp.image.repository` | `mcp` | |
| `mcp.image.tag` | `latest` | |
| `agent.image.repository` | `agent` | |
| `agent.image.tag` | `latest` | |
| `frontend.image.repository` | `frontend` | |
| `frontend.image.tag` | `latest` | |

### Replicas and resources

| Value | Default | Description |
|---|---|---|
| `embeddings.replicas` | `1` | Keep at 1 — the model is loaded into memory per replica |
| `embeddings.resources.requests.cpu` | `2` | |
| `embeddings.resources.requests.memory` | `4Gi` | |
| `mcp.replicas` | `1` | Stateless MCP server — safe to scale horizontally once `postgres` is reachable |
| `mcp.resources.requests.cpu` | `1` | |
| `mcp.resources.requests.memory` | `2Gi` | |
| `postgres.resources.requests.cpu` | `1` | Single-instance Postgres — not scaled horizontally |
| `postgres.resources.requests.memory` | `2Gi` | |
| `postgres.storage.size` | `10Gi` | PVC size for the Postgres data directory |
| `agent.replicas` | `1` | Stateless — safe to scale horizontally |
| `agent.resources.requests.cpu` | `1` | |
| `agent.resources.requests.memory` | `2Gi` | |
| `frontend.replicas` | `1` | Stateless — safe to scale horizontally |
| `frontend.resources.requests.cpu` | `500m` | |
| `frontend.resources.requests.memory` | `1Gi` | |

### Storage

Two different storage mechanisms are used:

- **Postgres data** (`postgres.storage.size`, default `10Gi`) is a plain, dynamically-provisioned `PersistentVolumeClaim` using the cluster's default StorageClass (Azure Disk / `managed-csi` on AKS). No pre-creation needed — Postgres needs real block storage, not file-share storage.
- **Embedding model cache** still uses a static Azure Files PersistentVolume. The share must exist in the storage account before installing.

| Value | Default | Description |
|---|---|---|
| `postgres.storage.size` | `10Gi` | PVC size for the Postgres data directory |
| `storage.modelCache.shareName` | `model-cache` | Azure Files share for the BAAI/bge-m3 model cache |
| `storage.modelCache.size` | `10Gi` | PVC size request |

### Readiness probe tuning

The embeddings service takes ~2 minutes to load its model. If pods are being killed before they finish starting (e.g. on slow nodes or a cold model cache), increase the initial delay:

```bash
--set embeddings.readinessProbe.initialDelaySeconds=180
```

| Value | Default |
|---|---|
| `embeddings.readinessProbe.initialDelaySeconds` | `120` |
| `embeddings.readinessProbe.periodSeconds` | `15` |
| `embeddings.readinessProbe.failureThreshold` | `10` |

### Frontend service type

By default the frontend is exposed via a `LoadBalancer` service (Azure assigns a public IP). To use an existing Ingress controller instead, set:

```bash
--set frontend.service.type=ClusterIP
```

Then add your own Ingress resource pointing to the `frontend` service on port `3000`.

## Microsoft Entra SSO setup

The UI signs users in via SAML2 against a Microsoft Entra ID enterprise application. The chart requires `auth.baseUrl` and the three `saml.*` values below (and `deploy-aks.sh` prompts for them).

**1. Create the enterprise app** (Entra admin center → Enterprise applications → New application → Create your own application → "Integrate any other application you don't find in the gallery"), then open *Single sign-on → SAML*.

**2. Basic SAML Configuration** — use the public HTTPS URL users will visit (`<BASE>`):

| Entra field | Value |
|---|---|
| Identifier (Entity ID) | `<BASE>` (or whatever you set as `saml.spEntityId`) |
| Reply URL (ACS) | `<BASE>/api/auth/saml/acs` |
| Sign-on URL | `<BASE>/login` |

The app also serves SP metadata at `<BASE>/api/auth/saml/metadata`, which can be uploaded in this dialog instead of typing the values.

**3. Attributes & Claims** — keep the defaults. The app reads the UPN (`.../claims/name`) as the user identity, and `.../claims/groups` / `.../claims/tenantid` for the optional checks. To restrict access by group, add a *groups claim* (Security groups → Group ID).

**4. Users and groups** — assign the people or groups that may sign in (Entra blocks everyone else before they reach the app).

**5. Collect the values from section 4 "Set up" and the certificate card:**

| Entra field | Helm value |
|---|---|
| Login URL | `saml.entryPoint` |
| Microsoft Entra Identifier | `saml.idpIssuer` |
| Certificate (Base64) | `saml.idpCert` — contents of the downloaded `.cer` **without** the `-----BEGIN/END CERTIFICATE-----` lines, on one line |
| Directory (tenant) ID, optional | `saml.tenantId` — rejects assertions from other tenants |
| Group object IDs, optional | `saml.allowedGroups` — comma-separated; use `--set-string` |

```bash
helm upgrade --install duck-agent ./deploy/helm/duck-agent ... \
  --set auth.secret="$(openssl rand -base64 48)" \
  --set auth.baseUrl=https://duck.example.com \
  --set saml.entryPoint="https://login.microsoftonline.com/<tenant-id>/saml2" \
  --set saml.idpIssuer="https://sts.windows.net/<tenant-id>/" \
  --set saml.idpCert="$(grep -v -- ----- entra.cer | tr -d '\n')" \
  --set saml.tenantId="<tenant-id>"
```

Notes:

- `auth.baseUrl` must be the externally visible URL (Entra requires HTTPS for anything but localhost, so put TLS in front of the frontend LoadBalancer and point DNS at it). It must match the Reply URL exactly.
- The assertion signature is verified with `saml.idpCert`. Entra certificates expire (default 3 years): add a notification email in Entra, and when you rotate, update `saml.idpCert` and `helm upgrade`.
- Failed logins redirect to `/login?error=...`; the reason is logged by the frontend pod (`kubectl logs deploy/frontend -n duck-agent`).
- For local testing without Entra, `deploy/docker-compose.yml` has an optional `keycloak` service (`--profile local-idp`) that expects a realm export at `deploy/keycloak/entra-sim-realm.json`. That file is not committed (it holds a throwaway signing key); point the `SAML_*` values in `.env` at whatever IdP you use.

## Pure sync (CronJob)

An optional CronJob (`sync`) keeps Postgres in step with the Pure API. It is off by default; `deploy-aks.sh` turns it on when `PURE_API_KEY` is set (in `.env` or the environment), and then starts the first run immediately instead of seeding from JSONL.

| Value | Default | Description |
|---|---|---|
| `sync.enabled` | `false` | Create the CronJob and `pure-secret` |
| `sync.pureApiKey` | — | Pure API key (required when enabled; stored in the `pure-secret` Secret) |
| `sync.pureUrl` | `https://pure.eur.nl/ws/api` | Pure API base URL |
| `sync.schedule` | `0 3 * * *` | Cron schedule (UTC on AKS) |
| `sync.embedMaxPerRun` | `500` | Cap on documents embedded per run (`0` = all pending); the rest carries over |
| `sync.embedBatch` | `4` | Documents per embeddings request (keep small: the CPU pod also serves live search) |
| `sync.embedMaxChars` | `8000` | Truncate very long abstracts before embedding (`0` = no limit) |
| `sync.initialLookbackDays` | `30` | Used once, if the DB already has data but no sync watermark |

Behaviour per run:

- **DB empty / first run:** full load of all research outputs (resumable from a stored offset if the job dies), then embeddings.
- **Otherwise:** only outputs modified since the stored watermark (with a 1 h overlap), then embeddings for anything missing.
- Runs never overlap (`concurrencyPolicy: Forbid` plus a Postgres advisory lock); state lives in the `sync_state` table.
- Records deleted or withdrawn in Pure are **not** removed from Postgres.

```bash
kubectl create job sync-manual --from=cronjob/sync -n duck-agent   # run now
kubectl logs -f job/sync-manual -n duck-agent
```

To redo a full load, run `python sync.py --force-full` in a one-off job. Embedding the full dataset on the CPU `embeddings` pod takes hours; the job resumes on the next run if interrupted.

## Updating after a code change

Rebuild and push the changed image, then upgrade the release. Use a versioned tag rather than `latest` in production to make rollbacks reliable.

```bash
# Example: update the agent service
docker build --file Dockerfile.agent --tag <acr>.azurecr.io/agent:v1.1 .
docker push <acr>.azurecr.io/agent:v1.1

helm upgrade duck-agent ./helm/duck-agent \
  --namespace duck-agent \
  --reuse-values \
  --set agent.image.tag=v1.1
```

`--reuse-values` carries forward all previously supplied `--set` values (registry, keys, etc.) so you only need to specify what changed.

## Rollback

```bash
helm history duck-agent -n duck-agent          # list revisions
helm rollback duck-agent <revision> -n duck-agent
```

## Uninstall

```bash
helm uninstall duck-agent -n duck-agent
```

This removes all Kubernetes resources managed by the chart, including the Postgres PVC (and therefore its data). The model-cache PersistentVolume uses `reclaimPolicy: Retain`, so the underlying Azure Files data is **not** deleted by this. To also delete the Azure infrastructure:

```bash
az group delete --name duck-agent-rg --yes
```

## Startup order

Services start in dependency order enforced by init containers:

```
postgres (ready) ─┐
embeddings (ready) ┴─► mcp (ready)
                          └─► agent (ready)
                                └─► frontend
```

Each service's init container polls its upstream over the cluster-internal DNS name before the main container starts. This mirrors the Docker Compose `depends_on` / healthcheck behaviour.

## Secrets

Four Kubernetes Secrets are created by the chart:

| Secret | Key | Source |
|---|---|---|
| `azure-ai-secret` | `api_key`, `api_base` | `--set azureAiApiKey=...`, `--set azureAiApiBase=...` |
| `auth-secret` | `auth_secret`, `app_base_url`, `saml_*` | `--set auth.secret/baseUrl=...`, `--set saml.entryPoint/idpIssuer/idpCert=...` |
| `postgres-secret` | `postgres_db`, `postgres_user`, `postgres_password`, `postgres_dsn` | `--set postgres.db/user/password=...` (`postgres_dsn` is composed from the other three) |
| `azure-files-secret` | `azurestorageaccountname`, `azurestorageaccountkey` | `--set storage.accountName/Key=...` |

These values are base64-encoded by Helm at install time and never written to `values.yaml`.

## deploy-aks.sh

The deploy script performs these steps in order:

1. Creates the resource group, ACR, and pushes all four images
2. Creates an AKS cluster (`Standard_B4ms` x 2 nodes) with `--attach-acr` so pods can pull images without image pull secrets
3. Creates an Azure Storage account with a file share for the embedding model cache (Postgres itself runs in-cluster with a dynamically-provisioned disk — no Azure Files share needed for it)
4. Runs `helm upgrade --install` with the required `--set` values, including `postgres.host` and the admin password
5. Seeds the database: runs `data/build_postgres.py` from your machine directly against the Flexible Server (your IP is firewalled in for the run)

Edit the variables at the top of the script to change resource names, location, or which JSONL file to seed from before running.
