# HUD Chat History & New Chat Design

**Date:** 2026-12-30  
**Status:** Approved

## Intent

Reload the most recent conversation from `~/.alfred/alfred.db` when Alfred starts, and let the user browse, switch, delete, and reset conversations directly from the HUD while keeping voice turns and typed chat synchronized on the same active session.

## Approaches Considered

1. **`Chats` tab in `SideDrawer` + `+ New` button in `HudHeader` (Selected)** — Keeps the center chat column wide, fits cleanly into the existing 960×640 HUD chrome, and leaves ample vertical room for auto-titled conversation previews, message counts, timestamps, and delete controls.
2. **Session dropdown + `+ New` button in `HudHeader`** — Keeps `Logs`/`Memory` visible at all times, but leaves too little space in the header for browsing or deleting past sessions.

## Design Summary

### Storage (`sidecar/alfred/brain/memory.py`)
- Add `SessionSummary(id, title, created_at, updated_at, message_count)`.
- Auto-set `sessions.title` from the first user message (whitespace collapsed, trimmed to 60 chars with `…`) when `title` is empty/null.
- Add `list_sessions(limit=50)` ordered by latest activity (`COALESCE(MAX(m.created_at), s.created_at) DESC`), `get_session(session_id)`, `get_latest_session_id()`, and `delete_session(session_id)` (cascading deletes to `messages`).
- Fall back to deriving a title from the first user message in `list_sessions` / `get_session` so pre-existing untitled rows in `~/.alfred/alfred.db` render readable labels immediately.
- Include message `id` in `get_messages()`.

### Sidecar API & Voice Sync (`sidecar/alfred/brain/agent.py`, `sidecar/alfred/server/api.py`)
- Restore `agent.session_id` to the most recent session on server startup when unset.
- Update `agent.session_id` whenever `Agent.run_turn` or `POST /api/chat` runs on an explicit `session_id` so voice and typed chat remain in sync.
- Add bearer-protected REST routes:
  - `GET /api/sessions` — returns `sessions` and `active_session_id`.
  - `POST /api/sessions/new` — clears `agent.session_id` lazily (no empty DB row created until the first message); returns 409 if a turn is active.
  - `GET /api/sessions/{session_id}/messages` — returns messages for a session (404 if missing).
  - `POST /api/sessions/{session_id}/select` — sets `agent.session_id`, broadcasts `session_changed`, and returns messages (409 if busy, 404 if missing).
  - `DELETE /api/sessions/{session_id}` — deletes a session (409 if deleting the active session during an active turn, 404 if missing) and clears/broadcasts `session_changed` if it was active.

### HUD Frontend (`apps/desktop/src/`)
- Extend `types.ts`, `client.ts`, and `useAlfred.ts` with session state, REST methods, `session_changed` WebSocket sync, and one-time startup hydration of the active/latest session.
- Add a `+ New` button in `HudHeader.tsx` (disabled while disconnected, sending, or streaming).
- Add a `Chats` tab to `SideDrawer.tsx` (keeping `Logs` as the default tab) with active highlighting, message count, timestamp, switch-on-click, and delete button.
- Guard switching/resetting/deleting while a turn is in progress so in-flight tokens never race session changes.

## Non-Goals
- Session renaming.
- Conversation search or filtering.
- Persisting tool-call badges in SQLite (historical turns reload user/assistant text).
