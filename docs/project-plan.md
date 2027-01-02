# Alfred — Project Plan & Roadmap

**Last Updated:** 2026-12-31  
**Status:** Living Project Plan (v1 Core, v1.1 Workflow Integrations, and v1.2 Safety & Reliability Complete; Phase A Next; Phases B–E Planned)

---

## 1. Executive Summary & Vision

**Alfred** is a privacy-preserving desktop AI assistant for macOS on Apple Silicon. It pairs a multimodal LLM (any OpenAI-compatible server; `Qwen4-35B-A3B` on Splash by default) with on-device speech recognition (`mlx-whisper`), neural text-to-speech (`kokoro-onnx` with macOS `say` fallback), hardware acoustic echo cancellation (`AVAudioEngine` `VoiceProcessingIO`), multi-monitor Retina screen vision, safety-gated macOS control, and an unobtrusive Floating Orb + expandable Full HUD.

### Product North Star
1. **Private by Default:** With the default local model, prompts, audio, screen captures, memories, and audit logs never leave the Mac. If the user chooses a model server elsewhere, it receives what the model is given, and the Privacy screen says so.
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
| **AI & OS Sidecar** | `sidecar/alfred/` | Python 3.12 (`uv`), FastAPI, Uvicorn, `openai` (`AsyncOpenAI`), Pydantic v2, SQLite3 | Loopback REST + WebSocket server (`alfred-server`) and standalone CLI (`alfred-cli`), LLM streaming/vision client, dynamic `reasoning_effort` router, session & fact persistence, safety guard, MCP client, and coding job dispatcher. |
| **On-Device Voice & Vision** | `sidecar/alfred/voice/`, `sidecar/alfred/tools/` | `mlx-whisper`, `kokoro-onnx`, `sounddevice`, Pillow, PyObjC (`AVFoundation`, `Quartz`, `ApplicationServices`) | Hardware-AEC duplex audio I/O, VAD speech segmentation, fuzzy wake-word + 5s follow-up window, sentence-streamed neural TTS, Quartz input injection, and Retina/multi-monitor screen capture & grounding. |
| **Build & Tooling** | Repo root, `apps/desktop/`, `scripts/` | `pnpm`, `cargo` / `rustc`, `uv`, Bash (`install-macos.sh`, `download-kokoro.sh`) | Frontend/Tauri builds (`pnpm`), Rust compilation/tests (`cargo`), Python dependency locking/tests (`uv`), and local macOS `.app` installation + Keychain code signing. |

### 2.2 Repository Layout

```text
Alfred/
├── .github/workflows/ci.yml          # Sidecar, Rust, and frontend CI
├── config/
│   └── settings.yaml                 # Persona, model server, effort mode, voice, safety & coding config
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
│   │   ├── brain/                    # LLMClient, Agent turn loop & effort router, SQLite MemoryStore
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
│  • Generates 64-hex token (sent by pipe) + allocates free 127.0.0.1 port      │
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
│    LLM server    │         │ Local MCP Servers │       │ Coding CLIs & Workspace  │
│ Qwen4-35B-A3B    │         │ (e.g. Hyperbox)   │       │ agy, claude, Rex helper  │
└──────────────────┘         └───────────────────┘       └──────────────────────────┘
```

### 2.4 Persistent User Data (`~/.alfred/`)

All user state lives outside git under `~/.alfred/` (overridable via `ALFRED_DATA_DIR`):
- `alfred.db` — SQLite database (`memories`, `sessions`, `messages`, `action_logs`, `kv_state`, `coding_jobs`). `messages.tool_records` keeps a redacted, shortened record of each reply's tool calls; the column is added to older databases on startup.
- `actions.log` — Append-only redacted JSONL audit trail of every tool execution attempt.
- `mcp.json` — Local stdio MCP server definitions (`0600` file permissions).
- `settings.json` — Settings the user has changed, layered over `config/settings.yaml` (`0600` file permissions). Replaces `voice.json`, which is renamed `voice.json.migrated` on first start.
- `window_state.json` — Last Floating Orb screen coordinates persisted by the Rust shell.
- `models/kokoro/` — Local ONNX weights (`kokoro-v1.0.onnx`, `voices-v1.0.bin`).
- `notes/` & `plugins/` — Local Markdown notes and user drop-in Python `ToolProvider` modules.

The installed app runs the Python code bundled in `Alfred.app/Contents/Resources/backend`, with its environment in `~/Library/Application Support/Alfred/venv`. Development builds run from the project folder.

---

## 3. Current Codebase Survey (Baseline Status)

### 3.1 Shipped Capabilities

All 5 foundational v1 stages plus six post-v1 milestones are implemented and tested on `main`:

| Milestone | Status | Key Deliverables |
|---|---|---|
| **Stage 1: Brain & Memory** | Complete | `LLMClient` streaming/tool-calling, British butler persona, `auto`/`low`/`high`/`xhigh` effort router, SQLite `MemoryStore`, `alfred-cli`. |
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

- **Web (`2`):** `read_page`, `web_search`.
- **System (`7`):** `get_time`, `set_volume`, `open_app`, `close_app` (`CONFIRM`), `open_url`, `check_permissions`, `set_window_mode`.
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
     - `sidecar/alfred/server/` is split by area: `api.py` builds the app, `runtime.py` coordinates turns and speech, and each `*_routes.py` holds one group of routes.
     - `apps/desktop/src/hooks/useAlfred.ts` (~1,015 lines) manages WebSocket lifecycle, capture hooks, chat streaming, sessions, memories, logs, MCP servers, and coding jobs in a single React hook.
  2. **Unified workspace commands:** There is no root `package.json` or `Makefile`/`justfile` yet to run full-stack verification (`pytest` + `cargo test` + `pnpm test` + `pnpm build`) in one command from the repo root.
  3. **Sidecar resilience:** The shell restarts a sidecar that stops, up to three times in ten minutes, then offers a **Restart** button. It does not detect one that is running but stuck; use **Restart Backend** in the menu bar.
  4. **Known safety gaps (from PR #3 and the capability analysis):** `run_shell` can still read credential files once approved. The private data check does not cover saved memories unless they are marked private, coding agents already allowed for a project, MCP servers not marked as public web, or plugin tools, which have no data labels unless they declare them.
  5. **Voice latency trade-off (from PR #4):** Spoken replies wait until the model finishes writing, because speech cannot be withdrawn. In single runs on the development Mac, text was ready to speak after 0.26s instead of 0.12s for a short answer, and 2.6s instead of 1.3s for about 150 words.

---

## 4. Phased Project Plan & Roadmap

This order replaces the earlier Phases 1–4. The reasoning, comparisons and sizes are in [`capability-analysis.md`](capability-analysis.md).

**Direction:** built for Tony first, then open source; any OpenAI-compatible model server, local by default; able to act unattended within set limits. Search queries may leave the Mac when a search is requested, with the provider shown.

**Already done from the earlier plan:** git ignores for `.pnpm-store/` and `.DS_Store`; CI for all three layers (PR #3); safety boundary fixes and grounded replies (PRs #3 and #4); storage of tool records (PR #4).

### Phase A — Foundations

**Goal:** Make Alfred configurable, stop repeated approvals, and close safety gaps. Design: [`2026-12-31-settings-and-approvals-design.md`](superpowers/specs/2026-12-31-settings-and-approvals-design.md).

1. ✅ **Settings store and modal** for persona, model, voice, safety, coding and privacy. Approval rules are added with item 2, and mail and calendar choices with Phase C.
2. ✅ **Approval rules:** allow once, for this chat, or always within a shown scope. Built-in blocks cannot be overridden.
3. ✅ **Safety gaps:** private data check before outbound tools, per-project approval for coding agents, destructive MCP tools always ask, reduced MCP environment, the recursive delete change, and the access token passed through a pipe so other programs cannot read it.
4. **Agent reliability:** ✅ token-based history instead of a 30-message cutoff, tool argument validation, and a first [evaluation suite](evaluations.md) against the local model.
5. ✅ **Sidecar recovery:** automatic restart, `restart_sidecar` command and tray action.
6. **Code structure:** ✅ `server/api.py` and `useAlfred.ts` split by area. Still to do: a root task runner for development, full tests and install.

**Manual checks:** [`testing-checklist.md`](testing-checklist.md) lists what has not been tried in the installed app yet.

**Exit Criteria:** Common settings need no YAML; repeated approvals can be saved; a hostile email cannot open a URL without approval; the sidecar recovers without relaunching the app.

### Phase B — Teach and Learn

**Goal:** Add new abilities without changing Alfred's core, and answer from sources Alfred has actually read.

**Proposed design and build order:** [`2026-12-31-research-and-knowledge-design.md`](superpowers/specs/2026-12-31-research-and-knowledge-design.md). Page reading and search come first.

1. ✅ **Skills** in the open `SKILL.md` format, loaded when needed, by name or by voice. Skills never grant permission. Research, reply drafting and coding job review are built in. Morning briefing and meeting preparation were added with the calendar in Phase C.
2. ✅ **Built-in page reading and search results,** so research works without an MCP server such as Firecrawl.
   - Search uses a search service. Pages are fetched directly first, with an agent browser only for pages that need JavaScript.
   - Put a small layer between Alfred and the browser so it can be swapped. Its actions are Alfred's own tools, under approval rules and the audit log.
   - ✅ **Trial:** macOS's own WebKit read 9 of 10 pages that need JavaScript every time, so `read_page` uses it when a page is empty without its scripts. agent-browser and Obscura were not needed. [Results and design](superpowers/specs/2027-01-01-browser-reading-design.md).
   - Bundle a pinned version. Ask before downloading a separate browser. Use a separate profile that is not signed in to anything.
3. ✅ **Search** across chats, notes and memories (FTS5), plus chat renaming and pinning.
4. ✅ **Memory:** sources, editing, private memories, and approval before outside content changes one. Once there are too many to load, pinned and newest ones are, and the rest are searched.
5. ✅ **Folder search and PDF reading** with citations, for folders the user chooses. Spotlight finds the files, so there is no second index.
6. ✅ **MCP protocol update** to 2026-07-28. The older handshake is tried first, because asking anything else first breaks some older servers.

**Exit Criteria:** A new workflow can be added with one `SKILL.md`; research answers cite pages Alfred read; servers using the old and new MCP protocols both connect.

### Phase C — Daily Work

**Goal:** Handle email, calendar, coding review and common Mac tasks from start to finish.

1. ✅ **Mail and calendar:** Apple Mail, Apple Calendar or an MCP server such as Hyperbox, chosen in Settings. Sending always asks. [Design](superpowers/specs/2027-01-01-mail-and-calendar-design.md). Apple's apps still have to be tried with real accounts.
2. ✅ **Outbound confirmation cards** with recipient, subject and body, editable before approval.
3. ✅ **Coding agents** ([design](superpowers/specs/2027-01-01-coding-agents-design.md)). Built in 0.20.0 and 0.21.0: live progress, a review step with diff and test results, agent questions answered from Alfred, a separate worktree per editing job, and project profiles.
4. ✅ **Website actions** ([design and trial results](superpowers/specs/2027-01-01-website-actions-design.md)): using websites and filling in forms in a window you can watch. Every form asks first. Passwords, paying and human checks are always yours. Built in 0.22.0. Signed-in sites come later, as their own release.
5. ✅ **Mac control** ([design and trial results](superpowers/specs/2027-01-02-mac-control-design.md)): use apps by their real buttons, fields and menus, built on macOS's own accessibility functions instead of Peekaboo. Passwords, terminals, browsers and Alfred himself are off limits, also for the older click, type and command tools. Built in 0.23.0.
6. ✅ **Chat history** ([design](superpowers/specs/2027-01-01-chat-steps-design.md)): show saved tool activity when a past chat is reopened. Built in 0.24.0. Since 0.25.1, saying or typing "Start a new chat" starts one.
7. ✅ **Voice** ([design and trial results](superpowers/specs/2027-01-02-voice-design.md)): neural speech detection (Silero VAD) that ignores other sounds, a wake-word sensitivity setting, and hotkeys you can change. Built in 0.25.0. Not yet tried with a real room and microphone.
8. **More ways to use the Mac** (later; the rest of Phase C doesn't wait for it):
   - **Shortcuts:** find and run the user's shortcuts from Apple's Shortcuts app. The [design](superpowers/specs/2027-01-01-shortcuts-design.md) is approved. Its trial still needs four test shortcuts.
   - **Window capture:** look at one app's window instead of the whole screen.
   - **Local OCR:** read text in images and on screen on this Mac, without the model.

**Exit Criteria:** Email triage through sending, reviewing a coding job, and common app tasks work by voice or HUD.

### Phase D — Unattended Work

**Goal:** Let Alfred work while the user is away, inside limits it cannot exceed.

1. **Read-only routines** on a schedule or trigger, in sessions separate from live chat.
2. **Run inbox:** what ran, what changed and what needs approval. Actions that need approval wait there.
3. **Notifications and quiet hours:** voice when idle, a subtle signal when busy.
4. **Command sandbox and undo.**
5. **Routines that make changes,** only after item 4, each with its own rules and limits.
6. **Pause all,** included in the emergency stop.

**Exit Criteria:** A morning briefing runs reliably, and tests show an approved routine cannot exceed its limits.

### Phase E — Open Source Release

**Goal:** Let someone else install and use Alfred without help.

1. **Contributor guide and security policy.** ✅ The license is MIT.
2. **Other local model servers:** test and document Ollama, LM Studio, llama.cpp and MLX. ✅ Alfred already adapts to what a server supports; add named profiles if switching often proves useful.
3. **First-run setup** for the model, vision, Kokoro voice files and macOS permissions; optional start at login.
4. **Documented interfaces** for skills and plugins.
5. **Notarized builds** with a bundled Python environment. ✅ Signed GitHub releases and in-app updates are done, and work without a GitHub login.
6. **Remote MCP servers** with OAuth, and tool search if evaluations show a need.

**Exit Criteria:** A new user on a clean Apple Silicon Mac can install and complete a first task using only the documentation.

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

The earlier "Ask-Before-Block" feature request is now part of the Phase A design, updated to match the current code.
