#!/bin/zsh
# Run docker compose with secrets from the macOS Keychain (never written to disk).
# Usage: scripts/compose.sh up -d   (any docker compose args)
set -euo pipefail
cd "${0:A:h}/.."
# Assign separately so set -e catches a locked/missing keychain item (export masks the exit status).
# Use a URL-safe password (hex/base64url): it is interpolated into DATABASE_URL unescaped.
LLM_LAB_DB_PASSWORD="$(security find-generic-password -s llm-lab-postgres -a postgres -w)"
export LLM_LAB_DB_PASSWORD
PIPELINES_API_KEY="$(security find-generic-password -s llm-lab-pipelines -a pipelines -w)"
export PIPELINES_API_KEY
exec docker compose "$@"
