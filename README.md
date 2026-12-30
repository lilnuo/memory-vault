# Memory Vault (`v1.3.1`)

Local, zero-dependency cross-conversation memory plugin for **Google Antigravity**, built to quietly learn your **preferences**, **pitfalls**, and **decisions** across dialogs — backed by controlled version benchmarks and a pure-Python Sidecar UI panel.

## Key Capabilities

- **Two-Stage Cross-Session Preference Learning (`observations` → `memories`)**: Implicit habits are staged in a zero-token observation pool (`memory_observe` + `Stop` hook facets) and auto-promoted only after corroboration across **`>= 2` distinct conversations**, eliminating one-off temporary-instruction noise.
- **Context-Aware Recall Gating**: Two-tier `STOPWORDS` + `GENERIC_CONTEXT_TERMS` filtering keeps generic chatter at **0% false-positive token waste** while preserving 100% recall on concrete technical context.
- **Progressive Disclosure + Compaction Sync**: `★5` core redlines inject in full; `★4` high-value memories inject as a compact 1-line index (expanded on demand via `PreInvocation` or `memory_get`); automatically re-syncs after `/compact`.
- **SHA-256 Tombstones & Secret Guard**: Permanently forgotten memories cannot be resurrected by background collection; API keys/tokens/private keys are hard-blocked at the storage layer.
- **Git-Root Scoping & Auto Markdown Mirror**: Subdirectories and Git worktrees normalize to the main repository root; every write atomically refreshes `~/.gemini/memory-vault/MEMORIES.md`.
- **Pure-Python Sidecar UI**: Zero Node.js or third-party dependencies (`127.0.0.1` + timing-safe token auth, zero `innerHTML`/`eval`) with **Memory List**, **Observing Pool (`观察中`)**, **MEMORIES.md**, and **Tombstones (`墓碑`)** views.

## Install / Update

```bash
chmod +x ./install.sh && ./install.sh
```

## Version Evolution & Quantitative Benchmarks

- Full release history: [CHANGELOG.md](./CHANGELOG.md)
- Controlled-variable data comparison (`v1.0` → `v1.3`): [benchmarks/RESULTS.md](./benchmarks/RESULTS.md)
- Re-run benchmarks locally: `python3 benchmarks/eval_versions.py`
- Run regression tests (Python 3.9+): `python3 -m unittest discover -s tests -v`
