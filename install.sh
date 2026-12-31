#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
ADAPTER_DIR="${REPO_DIR}/adapters/antigravity"
TARGET_DIR="${MEMORY_VAULT_INSTALL_DIR:-${HOME}/.gemini/config/plugins/memory-vault}"

mkdir -p "${TARGET_DIR}"

# Sync core engine + Antigravity adapter runtime files into Antigravity's plugin directory
for item in README.md assets lib memory_vault rules server skills; do
  rm -rf "${TARGET_DIR}/${item}"
  cp -R "${REPO_DIR}/${item}" "${TARGET_DIR}/${item}"
done

for item in plugin.json mcp_config.json hooks.json hooks; do
  rm -rf "${TARGET_DIR}/${item}"
  cp -R "${ADAPTER_DIR}/${item}" "${TARGET_DIR}/${item}"
done

rm -rf "${TARGET_DIR}/sidecars"
mkdir -p "${TARGET_DIR}/sidecars"
cp -R "${ADAPTER_DIR}/sidecar" "${TARGET_DIR}/sidecars/memory-vault"

# Patch mcp_config.json to point cleanly at the installed plugin's server script
python3 - "${TARGET_DIR}/mcp_config.json" "${TARGET_DIR}/server/mcp_server.py" <<'PYEOF'
import json, sys
from pathlib import Path
cfg_path, server_path = Path(sys.argv[1]), sys.argv[2]
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
cfg["mcpServers"]["store"]["args"] = [server_path]
cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PYEOF

chmod +x "${TARGET_DIR}/server/mcp_server.py" "${TARGET_DIR}/hooks/"*.py "${TARGET_DIR}/sidecars/memory-vault/server.py"
echo "Installed memory-vault to ${TARGET_DIR}"
