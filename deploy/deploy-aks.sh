#!/usr/bin/env bash
set -euo pipefail

# Always run from repo root so relative paths (services/, deploy/helm/, etc.) resolve correctly
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# ---------------------------------------------------------------------------
# Configuration — edit these before running
# ---------------------------------------------------------------------------
RESOURCE_GROUP="duck-agent-rg"
LOCATION="westeurope"
ACR_NAME="duckagentacr"          # globally unique, lowercase, 5-50 chars
AKS_NAME="duck-agent-aks"
STORAGE_ACCOUNT="duckagentsa"    # globally unique, lowercase, 3-24 chars
FILE_SHARE_MODELS="model-cache"
HELM_RELEASE="duck-agent"
HELM_NAMESPACE="duck-agent"
PG_SERVER="duck-agent-pg"        # globally unique, lowercase; becomes <name>.postgres.database.azure.com
PG_ADMIN_USER="academic"
PG_DB="academic"
PG_SKU="Standard_B1ms"           # Burstable; raise (e.g. Standard_D2ds_v5 + --tier GeneralPurpose) for larger datasets
PG_STORAGE_GB=32
DATA_JSONL="./data/sample_data.jsonl"   # JSONL file to seed Postgres from

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log() { echo -e "\n\033[1;34m==> $*\033[0m"; }
require() { command -v "$1" &>/dev/null || { echo "Required tool not found: $1"; exit 1; }; }

require az
require docker
require helm
require kubectl
require python3

# ---------------------------------------------------------------------------
# 0. Secrets
# ---------------------------------------------------------------------------
if [[ -f .env ]]; then
  # shellcheck disable=SC2046
  export $(grep -v '^#' .env | xargs)
fi

if [[ -z "${AZURE_AI_API_KEY:-}" ]]; then
  read -rsp "Enter AZURE_AI_API_KEY: " AZURE_AI_API_KEY
  echo
fi

if [[ -z "${AZURE_AI_API_BASE:-}" ]]; then
  read -rsp "Enter AZURE_AI_API_BASE: " AZURE_AI_API_BASE
  echo
fi

if [[ -z "${POSTGRES_PASSWORD:-}" ]]; then
  read -rsp "Enter POSTGRES_PASSWORD (admin password for the Azure PostgreSQL Flexible Server): " POSTGRES_PASSWORD
  echo
fi

# Microsoft Entra ID (SAML) — see deploy/helm/README.md "Microsoft Entra SSO setup"
if [[ -z "${AUTH_SECRET:-}" ]]; then
  AUTH_SECRET=$(openssl rand -base64 48 | tr -d '\n')
  log "Generated AUTH_SECRET for session signing (add AUTH_SECRET to .env to keep sessions across redeploys)"
fi

if [[ -z "${APP_BASE_URL:-}" ]]; then
  read -rp "Enter APP_BASE_URL (public https URL users will visit; must match the Entra Reply URL host): " APP_BASE_URL
fi
if [[ -z "${SAML_ENTRY_POINT:-}" ]]; then
  read -rp "Enter SAML_ENTRY_POINT (Entra 'Login URL'): " SAML_ENTRY_POINT
fi
if [[ -z "${SAML_IDP_ISSUER:-}" ]]; then
  read -rp "Enter SAML_IDP_ISSUER (Entra 'Microsoft Entra Identifier'): " SAML_IDP_ISSUER
fi
if [[ -z "${SAML_IDP_CERT:-}" ]]; then
  read -rp "Enter SAML_IDP_CERT (Entra signing certificate, Base64, no PEM headers): " SAML_IDP_CERT
fi
# Optional: PURE_API_KEY enables the Pure sync CronJob (and replaces JSONL seeding below)
PURE_API_KEY="${PURE_API_KEY:-}"
PURE_URL="${PURE_URL:-https://pure.eur.nl/ws/api}"
SYNC_SCHEDULE="${SYNC_SCHEDULE:-0 3 * * *}"

# Optional: SAML_SP_ENTITY_ID (defaults to APP_BASE_URL), SAML_TENANT_ID, SAML_ALLOWED_GROUPS
SAML_SP_ENTITY_ID="${SAML_SP_ENTITY_ID:-}"
SAML_TENANT_ID="${SAML_TENANT_ID:-}"
SAML_ALLOWED_GROUPS="${SAML_ALLOWED_GROUPS:-}"

# ---------------------------------------------------------------------------
# 1. Resource group
# ---------------------------------------------------------------------------
log "Creating resource group: $RESOURCE_GROUP"
az group create \
  --name "$RESOURCE_GROUP" \
  --location "$LOCATION" \
  --output none

# ---------------------------------------------------------------------------
# 2. Azure Container Registry — build and push all images
# ---------------------------------------------------------------------------
log "Creating container registry: $ACR_NAME"
az acr create \
  --name "$ACR_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --sku Basic \
  --admin-enabled true \
  --output none

ACR_SERVER="${ACR_NAME}.azurecr.io"
ACR_PASSWORD=$(az acr credential show \
  --name "$ACR_NAME" \
  --query "passwords[0].value" \
  --output tsv)

log "Logging into ACR"
docker login "$ACR_SERVER" \
  --username "$ACR_NAME" \
  --password "$ACR_PASSWORD"

log "Building and pushing images"
docker build --platform linux/amd64 --file services/embeddings/Dockerfile --tag "${ACR_SERVER}/embeddings:latest" .
docker push "${ACR_SERVER}/embeddings:latest"

docker build --platform linux/amd64 --file services/mcp/Dockerfile --tag "${ACR_SERVER}/mcp:latest" .
docker push "${ACR_SERVER}/mcp:latest"

docker build --platform linux/amd64 --file services/agent/Dockerfile --tag "${ACR_SERVER}/agent:latest" .
docker push "${ACR_SERVER}/agent:latest"

docker build --platform linux/amd64 --file services/sync/Dockerfile --tag "${ACR_SERVER}/sync:latest" .
docker push "${ACR_SERVER}/sync:latest"

docker build --platform linux/amd64 --file ui/Dockerfile --tag "${ACR_SERVER}/frontend:latest" ui/
docker push "${ACR_SERVER}/frontend:latest"

# ---------------------------------------------------------------------------
# 3. AKS cluster — attach ACR so pods can pull images without image pull secrets
# ---------------------------------------------------------------------------
log "Creating AKS cluster: $AKS_NAME (this takes ~5 minutes)"
az aks create \
  --name "$AKS_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --node-count 2 \
  --node-vm-size Standard_B4ms \
  --attach-acr "$ACR_NAME" \
  --generate-ssh-keys \
  --output none

log "Fetching kubeconfig"
az aks get-credentials \
  --name "$AKS_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --overwrite-existing

# ---------------------------------------------------------------------------
# 4. Azure Files storage — replaces Docker volumes
# ---------------------------------------------------------------------------
log "Creating storage account: $STORAGE_ACCOUNT"
az storage account create \
  --name "$STORAGE_ACCOUNT" \
  --resource-group "$RESOURCE_GROUP" \
  --location "$LOCATION" \
  --sku Standard_LRS \
  --output none

STORAGE_KEY=$(az storage account keys list \
  --account-name "$STORAGE_ACCOUNT" \
  --resource-group "$RESOURCE_GROUP" \
  --query "[0].value" \
  --output tsv)

log "Creating file share for the embedding model cache"
az storage share create \
  --name "$FILE_SHARE_MODELS" \
  --account-name "$STORAGE_ACCOUNT" \
  --account-key "$STORAGE_KEY" \
  --output none

# ---------------------------------------------------------------------------
# 4b. Azure Database for PostgreSQL Flexible Server
#     Public access, locked down by firewall to the AKS outbound IP and this machine
# ---------------------------------------------------------------------------
log "Creating PostgreSQL Flexible Server: $PG_SERVER (this takes ~5 minutes)"
MY_IP=$(curl -fsS https://api.ipify.org)

AKS_OUTBOUND_IP_ID=$(az aks show \
  --name "$AKS_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --query "networkProfile.loadBalancerProfile.effectiveOutboundIPs[0].id" \
  --output tsv)
AKS_OUTBOUND_IP=$(az network public-ip show --ids "$AKS_OUTBOUND_IP_ID" --query ipAddress --output tsv)

az postgres flexible-server create \
  --name "$PG_SERVER" \
  --resource-group "$RESOURCE_GROUP" \
  --location "$LOCATION" \
  --version 16 \
  --tier Burstable \
  --sku-name "$PG_SKU" \
  --storage-size "$PG_STORAGE_GB" \
  --admin-user "$PG_ADMIN_USER" \
  --admin-password "$POSTGRES_PASSWORD" \
  --public-access "$AKS_OUTBOUND_IP" \
  --yes \
  --output none

az postgres flexible-server db create \
  --server-name "$PG_SERVER" \
  --resource-group "$RESOURCE_GROUP" \
  --name "$PG_DB" \
  --output none

# Allow this machine to seed the database
az postgres flexible-server firewall-rule create \
  --server-name "$PG_SERVER" \
  --resource-group "$RESOURCE_GROUP" \
  --name seed-client \
  --start-ip-address "$MY_IP" \
  --end-ip-address "$MY_IP" \
  --output none

# pgvector must be allow-listed before CREATE EXTENSION vector works
az postgres flexible-server parameter set \
  --server-name "$PG_SERVER" \
  --resource-group "$RESOURCE_GROUP" \
  --name azure.extensions \
  --value VECTOR \
  --output none

PG_HOST="${PG_SERVER}.postgres.database.azure.com"

# ---------------------------------------------------------------------------
# 5. Helm install
# ---------------------------------------------------------------------------
log "Installing Helm chart"
helm upgrade --install "$HELM_RELEASE" ./deploy/helm/duck-agent \
  --namespace "$HELM_NAMESPACE" \
  --create-namespace \
  --set image.registry="$ACR_SERVER" \
  --set azureAiApiKey="$AZURE_AI_API_KEY" \
  --set azureAiApiBase="$AZURE_AI_API_BASE" \
  --set storage.accountName="$STORAGE_ACCOUNT" \
  --set storage.accountKey="$STORAGE_KEY" \
  --set postgres.host="$PG_HOST" \
  --set postgres.user="$PG_ADMIN_USER" \
  --set postgres.db="$PG_DB" \
  --set postgres.password="$POSTGRES_PASSWORD" \
  --set auth.secret="$AUTH_SECRET" \
  --set auth.baseUrl="$APP_BASE_URL" \
  --set saml.entryPoint="$SAML_ENTRY_POINT" \
  --set saml.idpIssuer="$SAML_IDP_ISSUER" \
  --set saml.idpCert="$SAML_IDP_CERT" \
  --set saml.spEntityId="$SAML_SP_ENTITY_ID" \
  --set saml.tenantId="$SAML_TENANT_ID" \
  --set-string saml.allowedGroups="$SAML_ALLOWED_GROUPS" \
  ${PURE_API_KEY:+--set sync.enabled=true} \
  ${PURE_API_KEY:+--set sync.pureApiKey="$PURE_API_KEY"} \
  ${PURE_API_KEY:+--set sync.pureUrl="$PURE_URL"} \
  ${PURE_API_KEY:+--set-string sync.schedule="$SYNC_SCHEDULE"} \
  --wait \
  --timeout 10m

# ---------------------------------------------------------------------------
# 6. Seed the database
# ---------------------------------------------------------------------------
if [[ -n "$PURE_API_KEY" ]]; then
  # The sync job builds the database from the Pure API when it is empty (full load, then
  # embeddings), and the CronJob keeps it current afterwards. Start the first run now.
  log "Starting the initial Pure sync (full load; follow with: kubectl logs -f -n $HELM_NAMESPACE job/sync-initial)"
  kubectl create job sync-initial --from=cronjob/sync --namespace "$HELM_NAMESPACE" 2>/dev/null \
    || echo "  job sync-initial already exists; delete it first to rerun"
else
  log "Seeding Azure PostgreSQL from $DATA_JSONL"
  pip install -q -r data/requirements.txt

  PGHOST="$PG_HOST" PGPORT=5432 PGDATABASE="$PG_DB" PGUSER="$PG_ADMIN_USER" PGPASSWORD="$POSTGRES_PASSWORD" PGSSLMODE=require \
    python3 data/build_postgres.py --input "$DATA_JSONL"
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
log "Waiting for frontend LoadBalancer IP..."
kubectl get service frontend \
  --namespace "$HELM_NAMESPACE" \
  --watch=false \
  --output jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true

FRONTEND_IP=$(kubectl get service frontend \
  --namespace "$HELM_NAMESPACE" \
  --output jsonpath='{.status.loadBalancer.ingress[0].ip}')

echo ""
echo "  Frontend LoadBalancer IP: ${FRONTEND_IP}"
echo "  Point DNS for ${APP_BASE_URL} at this IP (terminate TLS in front of it), then verify in Entra:"
echo "    Identifier (Entity ID): ${SAML_SP_ENTITY_ID:-$APP_BASE_URL}"
echo "    Reply URL (ACS):        ${APP_BASE_URL%/}/api/auth/saml/acs"
echo "    SP metadata:            ${APP_BASE_URL%/}/api/auth/saml/metadata"
echo ""
echo "Useful commands:"
echo "  kubectl get pods -n $HELM_NAMESPACE           # check pod status"
echo "  kubectl logs -n $HELM_NAMESPACE deploy/embeddings  # service logs"
echo "  helm upgrade duck-agent ./deploy/helm/duck-agent ... # redeploy after changes"
echo "  helm uninstall duck-agent -n $HELM_NAMESPACE        # tear down"
echo "  ./deploy/update-aks.sh SERVICE                      # build, push, and deploy service with next tag"
