# Alfred Stdio MCP Integrations Design

**Date:** 2026-12-30  
**Status:** Approved

## Intent

Connect Alfred to local stdio MCP servers—starting with Hyperbox Email Client—with smart safety gating, secret-safe configuration outside git, and a live HUD interface to add, inspect, configure, reload, and remove MCP integrations without restarting the app.

## Approaches Considered

1. **Zero-dependency async stdio JSON-RPC 2.0 client + `MCP` modal in HUD (Selected)** — Avoids adding `mcp` SDK dependency churn, gives Alfred full control over stream limits, stderr draining, subprocess cleanup, reconnects, and redaction, and keeps the narrow `SideDrawer` clean while giving pasted JSON snippets and tool lists plenty of room.
2. **PyPI `mcp` SDK + `SideDrawer` tab** — Heavier dependency surface and too cramped for pasting `mcpServers` JSON configs and inspecting tool schemas.

## Design Summary

### Config & Secret Safety
- Add `Settings.mcp_config_path` pointing to `~/.alfred/mcp.json` (written with `0600` permissions, outside git).
- Standard schema: `{"mcpServers": {"<name>": {"command", "args", "env", "enabled", "safety"}}}`.
- Add `hyperbox_api_key` (`\bhbk_[A-Za-z0-9_-]{12,}\b`) redaction to `SafetyGuard`, plus `--key` / sensitive-flag argument redaction in `MCPManager` so secrets never appear in REST responses, HUD views, audit logs, or error logs.

### Smart Safety Gating
- Per-server override: `"smart"` (default), `"confirm"`, or `"safe"`.
- In `"smart"` mode:
  - Destructive annotation (`destructiveHint: true`) or destructive name tokens (`delete`, `remove`, `trash`, `purge`, `expunge`, `destroy`, `wipe`, `empty`, `erase`) → `CONFIRM` (`destructive=True`).
  - `readOnlyHint: true` → `SAFE` (auto-run).
  - `readOnlyHint: false` → `CONFIRM`.
  - Unannotated write tokens (`send`, `reply`, `forward`, `create`, `compose`, `draft`, `write`, `update`, `edit`, `modify`, `set`, `move`, `archive`, `mark`, etc.) → `CONFIRM`.
  - Unannotated read tokens (`get`, `list`, `read`, `search`, `find`, `fetch`, `count`, `show`, `view`, `check`, `status`, `whoami`, etc.) → `SAFE`.
  - Unknown unannotated tools → `CONFIRM`.

### Sidecar Lifecycle & REST API
- `MCPManager` connects enabled stdio servers on startup (`api.py` lifespan and `cli.py`), registers tools as `mcp_<server>_<tool>` (sanitized to 64 chars), isolates per-server startup errors, auto-reconnects once on mid-session crash, and terminates child processes on shutdown.
- Bearer-protected routes:
  - `GET /api/mcp/servers`
  - `POST /api/mcp/servers` (supports pasted `mcpServers` JSON or manual entry; hot-connects live)
  - `POST /api/mcp/servers/{name}/reload`
  - `POST /api/mcp/servers/{name}/update` (`enabled`, `safety`)
  - `DELETE /api/mcp/servers/{name}`

### HUD UI
- `MCP` button in `HudHeader` (showing connected/total counts) opens `McpModal`.
- Shows configured servers, status, redacted command preview, safety selector, reload/enable/disable/remove actions, and expandable tool list with tier badges.
- Add Server form supports both `Paste JSON` (default) and `Manual` tabs with inline error handling.
- Pressing `Escape` closes the modal before collapsing the HUD to Orb.

## Non-Goals
- Remote SSE/HTTP MCP transports (stdio only for now).
- Interactive OAuth browser flows inside the HUD.
