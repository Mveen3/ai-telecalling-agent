#!/usr/bin/env bash
# Deploy the hosted demo to Google Cloud Run (Mumbai region) with Gemini on Vertex AI.
#
# What it does (idempotent: safe to run again after a code change):
#   1. enables the needed Google Cloud APIs;
#   2. creates a dedicated service account with only the roles the app needs (Vertex AI user, secret access);
#   3. copies the keys from your local .env into Secret Manager WITHOUT printing them;
#   4. stages only the image's inputs (scripts/stage_build_context.sh), builds them with Cloud Build and deploys;
#   5. prints the public URL.
#
# Usage:
#   PROJECT_ID=my-gcp-project ./scripts/deploy_gcp.sh
# Optional variables: REGION (default asia-south1), SERVICE (default marico-gt-voice-agent),
#   VERTEX_LOCATION (default global), MIN_INSTANCES (default 1; set 0 after the demo to stop idle charges).
#
# Before the first run: install the gcloud CLI, run "gcloud auth login", link billing to the project, and set
# SARVAM_API_KEY and CONSOLE_PASSCODE in .env (GEMINI_API_KEY too, for the Assamese voice and the speech backup).
#
# Decisions:
# * Cloud Run over GKE or a VM: a public HTTPS URL, WebSockets, no servers to manage, and min/max instances.
# * ONE instance (max 1): online phones, ringing calls and live call state are held in memory, so every WebSocket
#   must reach the same process. A multi-instance deployment would move that state to Memorystore (Redis).
# * Secrets in Secret Manager, never in the image or in plain environment variables of the service.
# * Gemini through Vertex AI with the service account (no API key in production). Pay-as-you-go Gemini Flash is
#   served from the "global" location; asia-south1 lists only some Flash models (not gemini-3.6-flash), and only
#   through Provisioned Throughput, a fixed commitment (per Google's model-location pages).
# * --concurrency 250 over Cloud Run's default 80: with one instance, every open WebSocket (phone presence, voice
#   calls, consoles) is a request that counts against the limit, so 80 would refuse sockets during a busy demo.
#   The app is asynchronous; live calls stay capped at web.max_concurrent_calls (3) in config/settings.yaml.
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID, e.g. PROJECT_ID=my-project ./scripts/deploy_gcp.sh}"
REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-marico-gt-voice-agent}"
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
MIN_INSTANCES="${MIN_INSTANCES:-1}"
SA_NAME="${SA_NAME:-marico-voice-agent}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/.env"
PY="${PYTHON:-$ROOT/.venv/bin/python}"

command -v gcloud >/dev/null || { echo "gcloud CLI not found: see docs/DEPLOYMENT.md (install, then gcloud auth login)"; exit 1; }
[ -f "$ENV_FILE" ] || { echo ".env not found at $ENV_FILE"; exit 1; }
[ -x "$PY" ] || PY="python3"

# Read one value from .env without echoing it (python-dotenv handles quotes and comments).
env_value() { "$PY" -c "import sys; from dotenv import dotenv_values; print(dotenv_values(sys.argv[1]).get(sys.argv[2]) or '', end='')" "$ENV_FILE" "$1"; }
has_value() { [ -n "$(env_value "$1")" ]; }

has_value SARVAM_API_KEY || { echo "SARVAM_API_KEY is empty in .env (speech needs it)"; exit 1; }
has_value CONSOLE_PASSCODE || { echo "Set CONSOLE_PASSCODE in .env first: it protects the public console"; exit 1; }

echo "==> Project $PROJECT_ID, region $REGION, service $SERVICE"
gcloud config set project "$PROJECT_ID" >/dev/null
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

echo "==> Enabling APIs (Cloud Run, Cloud Build, Artifact Registry, Vertex AI, Secret Manager)"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  aiplatform.googleapis.com secretmanager.googleapis.com --quiet

SA="$SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"
echo "==> Service account $SA"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name="Marico GT voice agent (Cloud Run)" --quiet
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$SA" \
  --role="roles/aiplatform.user" --condition=None --quiet >/dev/null
# Source deploys build with the default compute service account; new projects need this role for it.
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
  --role="roles/run.builder" --condition=None --quiet >/dev/null || true

# Create or update a secret from stdin and let the service account read it.
put_secret() {
  local name="$1"
  if gcloud secrets describe "$name" >/dev/null 2>&1; then
    gcloud secrets versions add "$name" --data-file=- --quiet >/dev/null
  else
    gcloud secrets create "$name" --replication-policy=automatic --data-file=- --quiet >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$name" --member="serviceAccount:$SA" \
    --role="roles/secretmanager.secretAccessor" --quiet >/dev/null
  echo "    secret $name: stored (value not shown)"
}

echo "==> Secrets"
SECRETS="SARVAM_API_KEY=SARVAM_API_KEY:latest,CONSOLE_PASSCODE=CONSOLE_PASSCODE:latest,SESSION_SECRET=SESSION_SECRET:latest"
env_value SARVAM_API_KEY | put_secret SARVAM_API_KEY
env_value CONSOLE_PASSCODE | put_secret CONSOLE_PASSCODE
if has_value SESSION_SECRET; then env_value SESSION_SECRET | put_secret SESSION_SECRET
elif ! gcloud secrets describe SESSION_SECRET >/dev/null 2>&1; then
  "$PY" -c "import secrets; print(secrets.token_urlsafe(48), end='')" | put_secret SESSION_SECRET
fi
if has_value GEMINI_API_KEY; then
  env_value GEMINI_API_KEY | put_secret GEMINI_API_KEY
  SECRETS="$SECRETS,GEMINI_API_KEY=GEMINI_API_KEY:latest"
else
  echo "    GEMINI_API_KEY not set: no Assamese voice and no speech backup (see docs/DEPLOYMENT.md)"
fi

echo "==> Staging the build context (only the image's inputs are uploaded)"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
"$ROOT/scripts/stage_build_context.sh" "$STAGE"

echo "==> Building and deploying (Cloud Build; the first build takes several minutes)"
# Concurrency 250 because every open WebSocket counts as one request on the single instance (see Decisions above).
gcloud run deploy "$SERVICE" \
  --source "$STAGE" \
  --region "$REGION" \
  --service-account "$SA" \
  --allow-unauthenticated \
  --execution-environment gen2 \
  --cpu 2 --memory 2Gi --cpu-boost \
  --min-instances "$MIN_INSTANCES" --max-instances 1 \
  --concurrency 250 --timeout 3600 --session-affinity \
  --port 8080 \
  --set-env-vars "GEMINI_BACKEND=vertex,GOOGLE_CLOUD_PROJECT=$PROJECT_ID,VERTEX_LOCATION=$VERTEX_LOCATION,TELECALLER_DB_PATH=/tmp/telecaller.db,TELECALLER_OUTPUTS=/tmp/outputs" \
  --set-secrets "$SECRETS" \
  --quiet

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo
echo "Deployed: $URL"
echo "  Marico console : $URL/console   (sign in with your CONSOLE_PASSCODE)"
echo "  Retailer phone : $URL/retailer"
echo "  Health check   : $URL/healthz"
echo "After the demo, stop idle charges with: MIN_INSTANCES=0 PROJECT_ID=$PROJECT_ID ./scripts/deploy_gcp.sh"
