# Coding Dispatcher (`agy` & `claude`) + Rex Workspace Integration

Date: 2026-12-31

## Intent

Rather than duplicating coding tooling (git diffs, test runners, code search, file editing) directly inside Alfred, Alfred should delegate coding work to the dedicated local CLIs already installed on this Mac—**Antigravity (`agy`)** and **Claude Code (`claude`)**—and pair them with the **Rex** terminal multiplexer so coding sessions can be inspected, interacted with, and handed off seamlessly.

In addition, Claude Code ships with a local Rex skill (`~/.claude/skills/rex/SKILL.md`) that expects `rex` to be on `PATH`. Because Alfred is launched from Finder (where Rex's helper binary directory is not on `PATH`), Alfred injects the Rex helper directory, `~/.local/bin`, and `/opt/homebrew/bin` into `PATH` when spawning `claude` and `agy`.

## Approach

**Async Background Dispatcher + Rex Interactive Handoff + Direct Rex Tools:**

1. **Active Project Tracking (`kv_state` in SQLite):**
   - Alfred stores `active_project` in `~/.alfred/alfred.db` (`kv_state` table).
   - `Agent.build_system_prompt()` appends `Active coding project: <path>` whenever set.
   - Project resolution accepts full paths or short names (exact or case-insensitive match under `coding.projects_root`), falling back to `active_project`, validated by `SafetyGuard.check_path_access`.

2. **Direct Rex Workspace Control (`sidecar/alfred/tools/rex.py`):**
   - Always invokes the CLI helper binary directly via `asyncio.create_subprocess_exec` (never `create_subprocess_shell`, and never `/Applications/Rex.app/Contents/MacOS/Rex`, which launches the GUI app).
   - Binary resolution order: configured `coding.rex_binary`, `shutil.which("rex")`, `/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex`.
   - Captured terminal output is redacted through `SafetyGuard.redact_text`.
   - Tools:
     - `rex_list_sessions` (`SAFE`) — list Rex sessions and their windows/focused block IDs.
     - `rex_capture_pane` (`SAFE`) — capture pane scrollback tail (redacted).
     - `rex_open_tab` (`SAFE`; `CONFIRM` when a `command` is given) — create a new Rex session/tab/split in a project directory, optionally running a command and focusing the session in the Rex app (`rex do session.select`, best-effort).
     - `rex_send_input` (`CONFIRM`) — pre-checked with `SafetyGuard.check_shell_command` on `text`, sends text and/or a key to an existing Rex block.

3. **Coding Dispatcher & Job Manager (`sidecar/alfred/tools/coding.py`):**
   - Persists jobs in SQLite `coding_jobs` table (`id`, `agent`, `mode`, `project_path`, `prompt`, `status`, `cli_session_id`, `rex_session_id`, `rex_block_id`, `output`, `error`, `exit_code`, `created_at`, `started_at`, `finished_at`).
   - On startup, any orphaned `running` jobs are marked `failed`.
   - `mode="plan"` (`ask_coding_agent`, `SAFE`): waits inline up to `coding.inline_wait_seconds` (`12.0`s); if still running, returns `{status: "running", job_id, ...}` and continues in the background.
   - `mode="edit"` (`run_coding_task`, `CONFIRM`): backgrounds immediately and returns the running job record.
   - Subprocesses run in their own process group (`start_new_session=True`) so `cancel_coding_job` can send `SIGTERM` then `SIGKILL` to the full group.
   - Job timeout defaults to `coding.job_timeout_seconds` (`600.0`s).
   - Output and errors are redacted via `SafetyGuard.redact_text` before persisting or returning.
   - `open_coding_session` opens an interactive `agy` (`-i` / `--resume`) or `claude` (`--resume`) tab in Rex, updating `rex_session_id` and `rex_block_id` on the job record when linked.
   - Tools:
     - `set_active_project` (`SAFE`)
     - `get_active_project` (`SAFE`)
     - `list_projects` (`SAFE`)
     - `ask_coding_agent` (`SAFE`)
     - `run_coding_task` (`CONFIRM`)
     - `list_coding_jobs` (`SAFE`)
     - `get_coding_job` (`SAFE`)
     - `cancel_coding_job` (`SAFE`)
     - `open_coding_session` (`SAFE`)

4. **Server Events, Voice Alerts & HUD UI:**
   - Broadcasts `coding_job_updated` WebSocket events on creation, updates, cancellation, completion, and Rex handoff.
   - When a **backgrounded** job reaches a terminal state (`completed`, `failed`, `cancelled`, `timed_out`) while voice is enabled and `VoiceState.IDLE` with no active turn, Alfred speaks a short status update.
   - REST endpoints (bearer-authenticated):
     - `GET /api/coding/jobs?limit=30`
     - `POST /api/coding/jobs/{job_id}/cancel`
     - `POST /api/coding/jobs/{job_id}/open`
   - HUD header adds a `Jobs` pill right before `MCP` (with a pulsing violet indicator and count when any job is running). Clicking opens `CodingJobsModal` with active project, status pills, expandable output/session ID, `Open in Rex`, and `Cancel`. `Escape` closes the modal before collapsing HUD to Orb.

## Defaults (`config/settings.yaml`)

```yaml
coding:
  projects_root: "~/Projects"
  default_agent: "agy"
  inline_wait_seconds: 12.0
  job_timeout_seconds: 600.0
  agy_binary: ""
  claude_binary: ""
  rex_binary: ""
```

## Security & Safety

- No shell interpolation: all subprocess calls use `create_subprocess_exec` with explicit argv lists.
- `SafetyGuard.check_path_access` validates project paths and `cwd` arguments.
- `SafetyGuard.check_shell_command` blocks dangerous text in `rex_send_input`.
- `SafetyGuard.redact_text` sanitizes captured Rex panes and coding job output/errors before storage, LLM return, or UI broadcast.
- `run_coding_task` and `rex_send_input` require explicit `CONFIRM` approval.
