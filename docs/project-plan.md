# Alfred — Project Plan & Roadmap

**Last Updated:** 2026-12-31  
**Status:** Living Project Plan (v1 Core, v1.1 Workflow Integrations, and v1.2 Safety & Reliability Complete; Phase 1 In Progress; Phases 2–4 Planned)

---

## 1. Executive Summary & Vision

**Alfred** is a 100% local, privacy-preserving desktop AI assistant for macOS on Apple Silicon. It pairs a local multimodal LLM (`Qwen4-35B-A3B` served via Splash on `127.0.0.1:8001/v1`) with on-device speech recognition (`mlx-whisper`), neural text-to-speech (`kokoro-onnx` with macOS `say` fallback), hardware acoustic echo cancellation (`AVAudioEngine` `VoiceProcessingIO`), multi-monitor Retina screen vision, safety-gated macOS control, and an unobtrusive Floating Orb + expandable Full HUD.

### Product North Star
1. **Zero-Cloud Privacy:** Prompts, audio, screen captures, memories, and audit logs never leave the Mac.
2. **Low-Latency Voice & Desktop Ergonomics:** Sub-second `low`-effort routing for quick voice/tool turns, speaker-safe hands-free barge-in, and a compact always-on-top Orb that stays out of the way until expanded.
3. **Daily Workflow Leverage:** Evolve beyond basic desktop control into a trusted daily operator for **managing email/communications** (via stdio MCP integrations) and **guiding software development** (orchestrating local `agy` and `claude` coding agents alongside the **Rex** terminal multiplexer).
4. **Defense-in-Depth Safety:** Explicit `SAFE` / `CONFIRM` / `BLOCKED` tool tiers, dual Click + Voice confirmation, hard secret/credential guards and redaction, dual JSONL + SQLite auditing, and an OS-level `Ctrl+Opt+Q` emergency stop owned by the Rust shell.

---

## 2. Architecture Record

> **Architectural Record:** Alfred's desktop application is a **Tauri v2** app built with **`pnpm`**. The frontend is **Vite + React + TypeScript** under `apps/desktop/src`, wrapped by a thin **Rust** native shell under `apps/desktop/src-tauri`. The AI, audio, vision, and tool runtime runs as a supervised **Python 3.12 (`uv`)** sidecar under `sidecar/`. **There is no Swift in this project.**

### 2.1 Technology Stack

| Layer | Location | Stack & Key Libraries | Responsibility |
|---|---|---|---|
| **Desktop Frontend** | `apps/desktop/src/` | Vite 6, React 19, TypeScript 5.7, Tailwind CSS v4, `@tauri-apps/api` v2, `react-markdown` + `remark-gfm`, Vitest | Single-bundle SPA routed by `?view=orb\|confirm\|hud`: audio-reactive `OrbCanvas`, `OrbConfirmPopover`, `HudWindow`, streaming GFM chat, telemetry/permissions rail, `SideDrawer` (`Logs`, `Memory`, `Chats`), `McpModal`, and `CodingJobsModal`. |
| **Desktop Shell** | `apps/desktop/src-tauri/` | Rust (2021 edition), Tauri v2 (`tray-icon`, `macos-private-api`), `tauri-plugin-global-shortcut`, `sysinfo`, `reqwest`, `libc` | Spawns & supervises the `uv` Python sidecar in an isolated process group (`setpgid`), generates per-launch bearer auth token, manages `orb` / `confirm` / `hud` windows, persists multi-monitor-clamped Orb coordinates, owns global hotkeys (`Option+Space`, `Ctrl+Opt+Q`), serves menu-bar tray & Mac telemetry. |
| **AI & OS Sidecar** | `sidecar/alfred/` | Python 3.12 (`uv`), FastAPI, Uvicorn, `openai` (`AsyncOpenAI`), Pydantic v2, SQLite3 | Loopback REST + WebSocket server (`alfred-server`) and standalone CLI (`alfred-cli`), Splash LLM streaming/vision client, dynamic `reasoning_effort` router, session & fact persistence, safety guard, MCP client, and coding job dispatcher. |
| **On-Device Voice & Vision** | `sidecar/alfred/voice/`, `sidecar/alfred/tools/` | `mlx-whisper`, `kokoro-onnx`, `sounddevice`, Pillow, PyObjC (`AVFoundation`, `Quartz`, `ApplicationServices`) | Hardware-AEC duplex audio I/O, VAD speech segmentation, fuzzy wake-word + 5s follow-up window, sentence-streamed neural TTS, Quartz input injection, and Retina/multi-monitor screen capture & grounding. |
| **Build & Tooling** | Repo root, `apps/desktop/`, `scripts/` | `pnpm`, `cargo` / `rustc`, `uv`, Bash (`install-macos.sh`, `download-kokoro.sh`) | Frontend/Tauri builds (`pnpm`), Rust compilation/tests (`cargo`), Python dependency locking/tests (`uv`), and local macOS `.app` installation + Keychain code signing. |

### 2.2 Repository Layout

```text
Alfred/
├── .github/workflows/ci.yml          # Sidecar, Rust, and frontend CI
├── config/
│   └── settings.yaml                 # Persona, Splash URL/model profiles, effort mode, voice, safety & coding config
├── apps/
│   └── desktop/                      # pnpm workspace: Vite + React/TypeScript frontend + Tauri v2 Rust shell
│       ├── package.json              # pnpm scripts (dev, build, test, tauri)
│       ├── vite.config.ts            # Vite 6 + React + Tailwind v4 config
│       ├── src/                      # TypeScript/React UI (windows/, components/, hooks/, lib/)
│       └── src-tauri/                # Rust shell (lib.rs, sidecar.rs, windows.rs, hotkeys.rs, telemetry.rs)
├── sidecar/                          # Python 3.12 uv project (pyproject.toml, uv.lock)
│   ├── alfred/
│   │   ├── main.py                   # FastAPI + WebSocket entrypoint (alfred-server)
│   │   ├── cli.py                    # Standalone text/voice CLI (alfred-cli)
│   │   ├── config.py                 # Pydantic settings + ~/.alfred path resolution
│   │   ├── brain/                    # SplashClient, Agent turn loop & effort router, SQLite MemoryStore
│   │   ├── voice/                    # AVAudioEngine AEC I/O, mlx-whisper STT, wake matcher, Kokoro/say TTS, pipeline
│   │   ├── tools/                    # ToolRegistry, SafetyGuard, system, input, files, memory, eyes, mcp, rex, coding, plugins/
│   │   └── server/                   # FastAPI routes (api.py) & WebSocket EventBus (ws.py)
│   └── tests/                        # Pytest unit, API, voice, MCP, coding/Rex, and E2E acceptance suites
├── scripts/
│   ├── download-kokoro.sh            # Downloads kokoro-v1.0.onnx & voices-v1.0.bin into ~/.alfred/models/kokoro/
│   └── install-macos.sh              # Builds Alfred.app via pnpm tauri build, installs to /Applications, signs for TCC stability
└── docs/
    ├── project-plan.md               # General project plan & roadmap (this document)
    └── superpowers/                  # Feature design specs and implementation plans
```

### 2.3 Process Topology & Local Security Boundary

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ Tauri v2 Process (Rust Shell + WKWebView Vite/TS Windows: orb, confirm, hud) │
│  • Generates 64-hex CSPRNG ALFRED_AUTH_TOKEN + allocates free 127.0.0.1 port │
│  • Owns OS global shortcuts (Opt+Space, Ctrl+Opt+Q) & menu-bar tray          │
│  • Hard fallback: SIGTERM → SIGKILL sidecar + job groups if /api/stop hangs  │
└───────────────────┬──────────────────────────────────────────┬───────────────┘
                    │ Bearer HTTP + WS (127.0.0.1:<port>)      │ setpgid() child supervision
                    ▼                                          ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ Python 3.12 Sidecar (uv run alfred-server)                                   │
│  • Agent + ToolRegistry + SafetyGuard + ConfirmationManager                  │
│  • VoicePipeline (AVAudioEngine AEC, mlx-whisper, Kokoro ONNX / say)         │
│  • SQLite (~/.alfred/alfred.db), Audit Log (actions.log), Config (mcp.json)  │
└──────┬───────────────────────────────┬───────────────────────────┬───────────┘
       │ OpenAI HTTP (127.0.0.1:8001)  │ JSON-RPC 2.0 (stdio)      │ Subprocess exec (pgid)
       ▼                               ▼                           ▼
┌──────────────────┐         ┌───────────────────┐       ┌──────────────────────────┐
│ Local Splash LLM │         │ Local MCP Servers │       │ Coding CLIs & Workspace  │
│ Qwen4-35B-A3B    │         │ (e.g. Hyperbox)   │       │ agy, claude, Rex helper  │
└──────────────────┘         └───────────────────┘       └──────────────────────────┘
```

### 2.4 Persistent User Data (`~/.alfred/`)

All user state lives outside git under `~/.alfred/` (overridable via `ALFRED_DATA_DIR`):
- `alfred.db` — SQLite database (`memories`, `sessions`, `messages`, `action_logs`, `kv_state`, `coding_jobs`). `messages.tool_records` keeps a redacted, shortened record of each reply's tool calls; the column is added to older databases on startup.
- `actions.log` — Append-only redacted JSONL audit trail of every tool execution attempt.
- `mcp.json` — Local stdio MCP server definitions (`0600` file permissions).
- `voice.json` — Selected TTS voice ID and playback speed persisted from the HUD.
- `window_state.json` — Last Floating Orb screen coordinates persisted by the Rust shell.
- `models/kokoro/` — Local ONNX weights (`kokoro-v1.0.onnx`, `voices-v1.0.bin`).
- `notes/` & `plugins/` — Local Markdown notes and user drop-in Python `ToolProvider` modules.

---

## 3. Current Codebase Survey (Baseline Status)

### 3.1 Shipped Capabilities

All 5 foundational v1 stages plus six post-v1 milestones are implemented and tested on `main`:

| Milestone | Status | Key Deliverables |
|---|---|---|
| **Stage 1: Brain & Memory** | Complete | `SplashClient` streaming/tool-calling, British butler persona, `auto`/`low`/`high`/`xhigh` effort router, SQLite `MemoryStore`, `alfred-cli`. |
| **Stage 2: Voice Pipeline** | Complete | `AVAudioEngine` `VoiceProcessingIO` hardware AEC, `mlx-whisper` + VAD, fuzzy `"Alfred"` wake word + 5s follow-up window, `kokoro-onnx` (`en-gb` phonemization + Markdown cleaning) + `say` fallback, speaker-safe barge-in, HUD voice picker & preview. |
| **Stage 3: Hands & Safety** | Complete | `ToolRegistry` + plugin loader, macOS system/input/file/note/memory tools, `SAFE`/`CONFIRM`/`BLOCKED` enforcement, secret path/credential/shell guards, Click + Voice confirmation, redacted audit log, `Ctrl+Opt+Q` emergency stop. |
| **Stage 4: Eyes (Vision)** | Complete | Active-display Quartz geometry + Retina scaling, WebSocket/IPC window self-hide handshake, `take_screenshot` inspection, and 5-step confirmation-gated `visual_click` loop. |
| **Stage 5: Tauri v2 Face** | Complete | Rust sidecar supervisor, tray menu, `orb` + `confirm` + `hud` windows, persisted multi-monitor Orb position, window-mode fast-path & dedup ack, GFM Markdown chat, live CPU/RAM/battery telemetry, TCC permission deep-links. |
| **v1.1a: HUD Chat History** | Complete | Auto-titled SQLite sessions, startup session hydration, `+ New` chat button, `Chats` tab in `SideDrawer`, synchronized voice & typed turns. |
| **v1.1b: Stdio MCP Integrations** | Complete | Zero-dependency async JSON-RPC 2.0 stdio client, `"smart"`/`"confirm"`/`"safe"` tier classification, API key & flag redaction, live `McpModal` manager. |
| **v1.1c: Coding Dispatcher & Rex** | Complete | Background/inline job runner for `agy` & `claude` (`ask_coding_agent`, `run_coding_task`), `active_project` tracking, direct `rex_*` workspace tools, idle voice completion alerts, `CodingJobsModal` with one-click `Open in Rex`. |
| **v1.1d: macOS Signing Helper** | Complete | `scripts/install-macos.sh` builds `/Applications/Alfred.app` and signs with local `"Alfred"` Keychain identity so macOS TCC permissions survive rebuilds. |
| **v1.2a: Safety Boundary Hardening & CI** ([PR #3](https://github.com/tdfleming/alfred/pull/3)) | Complete | Confirmation for `rex_open_tab` commands (`Tool.confirm_when`), emergency stop that also ends coding jobs, credential-file denials + `read_file` redaction, at-most-once MCP tool calls, `ALFRED_AUTH_TOKEN` removed from the sidecar environment, GitHub Actions CI for all three layers. |
| **v1.2b: Grounded Agent Replies** ([PR #4](https://github.com/tdfleming/alfred/pull/4)) | Complete | Text written before a tool call is withdrawn (`draft_discarded` event), past tool calls and results are replayed in later turns, reasoning is sent back within a turn, empty replies are retried once, and output/tool-round limits are explained. |

### 3.2 Built-In Tool Surface (36 Static Tools + Dynamic MCP Tools)

- **System (`8`):** `get_time`, `set_volume`, `open_app`, `close_app` (`CONFIRM`), `open_url`, `web_search`, `check_permissions`, `set_window_mode`.
- **Input (`4`, all `CONFIRM`):** `mouse_click`, `scroll`, `press_shortcut`, `type_text` (credential-guarded).
- **Files & Shell (`6`):** `read_note`, `write_note` (`CONFIRM`), `read_file` (secret-path guarded, secrets redacted), `write_file` (`CONFIRM`), `delete_file` (`CONFIRM`, destructive), `run_shell` (`CONFIRM`, destructive + blocklist).
- **Memory (`3`):** `remember_fact`, `list_memories`, `forget_fact`.
- **Eyes (`2`):** `take_screenshot`, `visual_click` (per-step `CONFIRM`, capped at 5 steps).
- **Rex (`4`):** `rex_list_sessions`, `rex_capture_pane`, `rex_open_tab` (`CONFIRM` when given a command), `rex_send_input` (`CONFIRM`, shell-guarded).
- **Coding (`9`):** `set_active_project`, `get_active_project`, `list_projects`, `ask_coding_agent`, `run_coding_task` (`CONFIRM`), `list_coding_jobs`, `get_coding_job`, `cancel_coding_job`, `open_coding_session`.
- **MCP (`dynamic`):** Any enabled server in `~/.alfred/mcp.json` registers `mcp_<server>_<tool>` tools under `smart` / `confirm` / `safe` gating.

### 3.3 Automated Test Baseline & Technical Debt Observations

- **Test Coverage (169 tests across 3 layers, run by CI on pull requests and pushes to `main`):**
  - **Python Sidecar (`sidecar/tests/`):** 124 `pytest` tests across 11 suites covering config/memory, agent loop, voice engines & pipeline, safety/registry, hands, eyes, server REST/WS API, MCP, coding/Rex, and E2E acceptance.
  - **Rust Shell (`apps/desktop/src-tauri/src/`):** 18 `cargo test` unit tests covering auth token/port allocation, `uv` path resolution, process-group reaping, hard emergency-stop fallback, confirm popover placement, multi-monitor Orb clamping, debounced persistence, and window-mode deduplication.
  - **Vite/TS Frontend (`apps/desktop/src/`):** 27 `vitest` tests across 4 suites (`client.test.ts`, `useAlfred.test.tsx`, `OrbConfirmPopover.test.tsx`, `HudWindow.test.tsx`).
- **Observed Codebase Hygiene & Growth Bottlenecks:**
  1. **Monolithic files approaching refactor thresholds:**
     - `sidecar/alfred/server/api.py` (~1,220 lines) concentrates runtime coordination, voice turn bridging, and 25+ REST/WS endpoints in one module.
     - `apps/desktop/src/hooks/useAlfred.ts` (~1,015 lines) manages WebSocket lifecycle, capture hooks, chat streaming, sessions, memories, logs, MCP servers, and coding jobs in a single React hook.
  2. **Unified workspace commands:** There is no root `package.json` or `Makefile`/`justfile` yet to run full-stack verification (`pytest` + `cargo test` + `pnpm test` + `pnpm build`) in one command from the repo root.
  3. **Sidecar resilience:** If `alfred-server` terminates unexpectedly (or is killed by the hard `Ctrl+Opt+Q` fallback when hung), `SidecarSupervisor` marks it unavailable rather than offering one-click or supervised restart from the Tauri shell.
  4. **Known safety gaps (from PR #3):** `run_shell` can still read credential files once approved, `open_url` does not ask for confirmation, and the `uv` launcher process still holds `ALFRED_AUTH_TOKEN` in its own environment.
  5. **Voice latency trade-off (from PR #4):** Spoken replies wait until the model finishes writing, because speech cannot be withdrawn. In single runs on the development Mac, text was ready to speak after 0.26s instead of 0.12s for a short answer, and 2.6s instead of 1.3s for about 150 words.

---

## 4. Phased Project Plan & Roadmap

### Phase 1 — Codebase Hygiene, Modularity & Runtime Resilience (Short-Term)

**Goal:** Keep iteration fast and reliable as daily-driver features expand, paying down structural growth from the rapid v1 → v1.1 sprint.

1. **Workspace & Build Ergonomics**
   - ✅ **Done:** `.pnpm-store/` and `.DS_Store` are ignored by git.
   - Add a root task runner (`Makefile` or root `package.json` scripts) for one-command dev, lint/typecheck, full-stack tests, and macOS `.app` install.
   - ✅ **Done (PR #3):** CI workflow (`.github/workflows/ci.yml`) running `pytest`, `cargo test`, `pnpm test`, and `tsc && vite build`.
   - Add a matching local verification script (can be a target in the root task runner).
2. **Modularize Sidecar Server & Frontend State**
   - Split `sidecar/alfred/server/api.py` into focused FastAPI `APIRouter` modules (`routes/status.py`, `routes/chat.py`, `routes/voice.py`, `routes/sessions.py`, `routes/mcp.py`, `routes/coding.py`) and extract `_ServerRuntime` into `server/runtime.py`.
   - Decompose `apps/desktop/src/hooks/useAlfred.ts` into composable hooks (`useSidecarSocket`, `useChatSessions`, `useMcpServers`, `useCodingJobs`) while preserving the `HudWindow` / `OrbWindow` public contract.
3. **Sidecar Watchdog & HUD Recovery**
   - Add a `restart_sidecar` Tauri IPC command and menu-bar tray action (`Restart Sidecar`) in `apps/desktop/src-tauri/src/sidecar.rs` so recovering from a hard emergency-stop kill or sidecar crash never requires relaunching `Alfred.app`.
   - Surface Splash named model profiles (`settings.yaml` → `splash.profiles`) in `HudHeader` for runtime endpoint/model switching.
4. **Safety & Agent Reliability Follow-Ups**
   - ✅ **Done (PR #3, PR #4):** Safety boundary fixes and grounded agent replies (see Section 3.1).
   - Address the remaining safety gaps listed in Section 3.3.
   - Review the agent areas PR #4 left unchanged: effort routing, tool selection, argument validation, context budgeting, and keeping reasoning between turns.

**Exit Criteria:** Clean `git status`, modular router/hook structure (<400 LOC per file), all existing + new restart tests green, and recovery from a forced sidecar kill without restarting the Tauri app.

---

### Phase 2 — Email, Triage & Knowledge Workflows (Core Daily Goal #1)

**Goal:** Turn the generic stdio MCP and SQLite session foundations into a polished, high-trust daily email, calendar, and personal knowledge workflow.

1. **Email & Triage Workflow Layer (on top of Stdio MCP)**
   - Validate and ship first-class presets/templates in `McpModal` for local email & productivity MCP servers (starting with **Hyperbox Email Client**).
   - **Rich Outbound Confirmation Cards:** Enhance `ConfirmCard` / `OrbConfirmPopover` so outbound communication tools (`send`, `reply`, `forward`, `archive`, `delete`) render structured recipient, subject, and body previews rather than raw JSON args.
   - **Inbox Briefing & Triage Skills/Prompts:** Guided voice and HUD workflows for *"Summarize unread priority emails"*, *"Draft a reply to..."* (draft-first by default), and action-item extraction into `~/.alfred/notes/`.
2. **Conversation & Memory Upgrades**
   - **Persisted Tool Badges (storage done in PR #4):** Tool name, redacted arguments, status, and result are now saved in `messages.tool_records`. Remaining: return them from the sessions API and show them in the HUD when a past session is reloaded.
   - **Session Search & Rename:** Add FTS5 full-text search across past `Chats`, inline session title editing in `SideDrawer`, and pinned conversations.
   - **Scoped & Searchable Memory:** Add FTS5/keyword retrieval for `memories` and `~/.alfred/notes/` so prompt context stays lean even after hundreds of saved facts and notes.

**Exit Criteria:** End-to-end daily email triage and draft/send confirmation working smoothly via voice and HUD; instant full-text search across chat history, notes, and saved memories.

---

### Phase 3 — Deep Development Orchestration & Proactive Assistance (Core Daily Goal #2)

**Goal:** Elevate Alfred from a coding job launcher into an interactive engineering co-pilot tightly paired with `agy`, `claude`, and `Rex`.

1. **Live Coding Job Telemetry & Review Loop**
   - **Streaming Job Output:** Stream incremental stdout/progress events from `CodingJobManager` over WebSocket (`coding_job_log_delta`) into `CodingJobsModal` so long `agy` / `claude` runs aren't opaque until exit.
   - **Diff & Status Digests:** Add read-only project status helpers (git branch, dirty file count, latest test/job summary) surfaced in the HUD project pill and inspectable by voice (*"What did Claude change in Alfred?"*).
   - **Project Profiles:** Store per-project preferences in SQLite (`default_agent`, preferred Rex layout, test command, custom context notes) automatically loaded when `set_active_project` switches repos.
2. **Opt-In Local Schedules & Watchers**
   - Lightweight local scheduler in the sidecar for user-defined routines (e.g., morning inbox + open PR/job digest, reminder timers, or watching a background build/test command in a Rex pane and alerting on failure).
   - Quiet-hours / notification policy (voice announcement when idle vs. subtle Orb pulse / HUD badge when focused or in a call).

**Exit Criteria:** Live-streaming job output in `CodingJobsModal`, voice-accessible diff/project digests, per-project agent defaults, and non-intrusive background completion/watcher alerts.

---

### Phase 4 — Audio/Vision Polish, Settings UI & Standalone Packaging (Long-Term)

**Goal:** Polish hardware edge cases, eliminate manual YAML editing for common preferences, and streamline single-machine app lifecycle.

1. **Audio & Vision Refinements**
   - Evaluate neural VAD (`silero-vad` ONNX) alongside RMS VAD to improve endpointing and false-wake rejection in noisy rooms.
   - Configurable hotkeys and wake-word sensitivity directly in a **HUD Settings Modal** (persisting user overrides cleanly without hand-editing `config/settings.yaml`).
   - Region / specific-window capture option for `Eyes` (`take_screenshot(window="...")`) and fast local OCR via macOS `Vision` framework (`pyobjc-framework-Vision`) for dense text screens before VLM reasoning.
2. **First-Run Diagnostics & Lifecycle Polish**
   - First-run readiness checklist inside the HUD verifying Splash reachability, `Qwen4-35B-A3B` vision capability, Kokoro ONNX model presence (with one-click trigger for `download-kokoro.sh`), and macOS TCC permissions.
   - Optional macOS Login Item toggle (`tauri-plugin-autostart`) so Alfred starts quietly in Menu-Bar + Orb mode on login.
   - Optional self-contained release packaging (bundled Python environment + signed/notarized `.dmg`) only if Alfred moves beyond single-Mac developer deployment.

---

## 5. Non-Goals & Architectural Guardrails

To keep Alfred fast, secure, and maintainable, the following remain explicit **non-goals**:
- **No Swift / Xcode UI fork:** All native desktop windowing, tray, hotkey, and sidecar lifecycle logic stays in Tauri v2 **Rust** (`apps/desktop/src-tauri`), and all UI stays in **Vite + React + TypeScript** (`apps/desktop/src`) built with **`pnpm`**.
- **No cloud LLM/STT/TTS dependency in core:** External network calls happen only when explicitly requested by a user tool (`web_search`, `open_url`) or an opt-in MCP server (such as fetching email).
- **No bypassing `ToolRegistry` / `SafetyGuard`:** Every new capability—whether built-in, Python plugin, MCP tool, or coding agent action—must flow through `ToolRegistry` tier enforcement, secret redaction, and `AuditLogger`.
- **No re-implementing an IDE inside Alfred:** File-heavy coding, multi-file refactors, and test loops belong in `agy` / `claude` and **Rex**, with Alfred acting as the conversational dispatcher, reviewer, and supervisor.
- **No network-exposed sidecar:** `alfred-server` binds strictly to `127.0.0.1` and requires per-launch bearer authentication on every REST and WebSocket route (except loopback `/health`).

---

## 6. Verification & Developer Workflow Reference

```bash
# 1. Python sidecar tests (124 tests)
cd sidecar && uv run pytest -v

# 2. Tauri Rust shell unit tests (18 tests)
cd apps/desktop/src-tauri && cargo test

# 3. Vite / TypeScript frontend tests & production build (27 tests)
cd apps/desktop && pnpm test && pnpm build

# 4. Run desktop app in development (spawns uv sidecar automatically)
cd apps/desktop && pnpm tauri dev

# 5. Build, sign (preserving macOS TCC grants), and install /Applications/Alfred.app
./scripts/install-macos.sh
```
### Feature Request: Confirmation Tier for Shell & Path Denylist (Ask-Before-Block)

**Motivation:** The current SafetyGuard treats every denylist match as a hard block with no opportunity for user confirmation. Commands like `shutdown`, `reboot`, or `halt` are blocked as firmly as `rm -rf /` or a fork bomb — there is no middle ground. A user who genuinely wants to shut down the Mac (or run another denylisted-but-legitimate command) must either manually disable the guard or do it outside Alfred entirely.

**Proposal:** Introduce a **three-tier** model for denylist entries instead of the current binary allow/block:

| Tier | Behaviour | Example |
|---|---|---|
| `allow` | Runs without confirmation | `ls`, `git status` |
| `confirm` | Prompts user (Click + Voice) before executing | `shutdown`, `reboot`, `rm -rf ~/Downloads` |
| `block` | Hard-refused, no override | `rm -rf /`, fork bomb, `dd` to raw devices |

**Implementation sketch:**
1. Extend `safety.json` schema: each denylist entry becomes `{ "pattern": "...", "tier": "confirm" | "block" }` (default: `block` for backward compatibility).
2. Split `shell_denylist` (regex list) into `shell_confirm_list` and `shell_block_list`; same for path denylist (`confirm_paths` vs `block_paths`).
3. When a `confirm`-tier match fires, route through the existing `ConfirmationManager` (Click + Voice popover) showing the full command and asking for explicit approval. On deny, log as `blocked_by_user` in the audit trail.
4. Path denylist entries that are truly critical (`~/.ssh`, Keychains, sudoers) remain hard `block` with no override path.
5. Update tests: new pytest cases for confirm-tier routing, user-denial audit logging, and backward-compat (missing `tier` field defaults to `block`).

**Phase placement:** Natural fit in **Phase 1** (Codebase Hygiene & Modularity) since it touches `SafetyGuard` internals that Phase 1 is already refactoring, or as a standalone quick win if preferred.