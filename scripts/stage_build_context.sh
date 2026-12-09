#!/usr/bin/env bash
# Copy the container image's inputs, and nothing else, into a directory for Cloud Build or a local docker build.
#
# Usage:
#   scripts/stage_build_context.sh DEST_DIR
#   docker build -t marico-gt-voice-agent DEST_DIR     # optional local check of the same context
#
# Decision: deploy from a staged copy over "gcloud run deploy --source ." with an ignore file, because only the
# listed inputs are ever uploaded, so .env, local notes and runtime outputs cannot reach Cloud Build.
set -euo pipefail

DEST="${1:?Usage: scripts/stage_build_context.sh DEST_DIR}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# The files the Dockerfile copies, plus the Dockerfile itself and its .dockerignore.
INPUTS=(Dockerfile .dockerignore requirements.txt pyproject.toml config data src)

mkdir -p "$DEST"
for item in "${INPUTS[@]}"; do
  cp -R "$ROOT/$item" "$DEST/"
done

# Drop interpreter caches and editable-install metadata that may exist in the working copy.
find "$DEST" \( -name __pycache__ -o -name '*.egg-info' -o -name '*.py[cod]' \) -prune -exec rm -rf {} +

echo "staged $(find "$DEST" -type f | wc -l | tr -d ' ') files in $DEST"
