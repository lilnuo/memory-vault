# Claude Code Adapter for Memory Vault

Drop-in MCP + lifecycle hooks integration for Claude Code (zero extra runtime dependencies).

## 1. Register the MCP Server

Install `memory-vault` (`pip install -e .`), then add the `mcpServers` block from `settings.snippet.json` (or run `memory-vault-cli client-config --client claude-code --with-hooks`).

## 2. Enable Lifecycle Hooks

Copy the `hooks` block from `settings.snippet.json` into `~/.claude/settings.json` (global) or `.claude/settings.json` (per project), replacing `/path/to/memory-vault` with your checkout path:

- **`SessionStart`** (`session_start.py`): Injects pinned `★5` memories and a compact `★4` index via `hookSpecificOutput.additionalContext`.
- **`UserPromptSubmit`** (`user_prompt_submit.py`): Runs context-gated FTS5 recall and records passive `hit_kind="inject"` counts.
- **`Stop`** (`stop_collector.py` → `bg_collect_claude.py`): Spawns a detached background worker that parses Claude Code JSONL transcripts, extracts explicit preferences and verified pitfalls, and optionally invokes `memory_vault.reflect` when `MEMORY_VAULT_REFLECT_PROVIDER` is configured. Respects `stop_hook_active=true` to prevent recursion.
