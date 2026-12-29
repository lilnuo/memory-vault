#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${HOME}/.gemini/config/plugins/memory-vault"
DATA_DIR="${HOME}/.gemini/memory-vault"

rm -rf "${TARGET_DIR}"
echo "Removed plugin directory ${TARGET_DIR}"

if [[ "${1:-}" == "--purge-data" ]]; then
  rm -rf "${DATA_DIR}"
  echo "Purged local memory data at ${DATA_DIR}"
else
  echo "Local memory data preserved at ${DATA_DIR} (pass --purge-data to remove)"
fi
