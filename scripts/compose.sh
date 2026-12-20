#!/bin/zsh
# Run docker compose with secrets from the macOS Keychain (never written to disk).
# Usage: scripts/compose.sh up -d   (any docker compose args)
set -euo pipefail
cd "${0:A:h}/.."
export LLM_LAB_DB_PASSWORD="$(security find-generic-password -s llm-lab-postgres -a postgres -w)"
exec docker compose "$@"
