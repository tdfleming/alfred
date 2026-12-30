# Jarvis Local macOS Assistant — Design Specification

**Date:** 2026-12-30  
**Workspace:** `/Users/tony/Projects/Jarvis`  
**Status:** Draft for User Approval

---

## 1. Intent & Why

Build a 100% local, privacy-preserving Jarvis-style desktop AI assistant for macOS (Apple Silicon), powered by the local `Qwen4-35B-A3B` multimodal model served by Splash (`http://127.0.0.1:8001/v1`).

Long-term, the assistant will evolve alongside the user's daily workflow to **manage email** and **guide development efforts**, with workflows discovered and refined incrementally through use. The goal of **v1** is full functional parity with the Decoding AI "ULTRON" macOS assistant build (Brain + Memory, Voice, Hands, Eyes, and Face), engineered with a clean modular tool/plugin architecture and a React + Rust desktop shell so future email, git/dev, and MCP integrations drop in cleanly without re-architecting the core.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals (v1)
- **100% local execution:** LLM inference (text, tool calling, vision) runs on local Splash (`127.0.0.1:8001`), speech-to-text and text-to-speech run locally on Apple Silicon, and memory/logs stay on disk. No cloud API keys required, and no audio or screenshots leave the Mac.
- **Full 5-layer parity with the reference build:**
  1. **Brain & Memory:** Jarvis persona, persistent cross-session memory, and dynamic `reasoning_effort` (`low` for fast voice/tool turns, `high`/`xhigh` for deeper planning/coding).
  2. **Voice:** Local STT, local neural TTS, fuzzy wake word (`"Jarvis"`), `Option+Space` quick-listen shortcut, ~8-second follow-up window without repeating the wake word, and **hands-free speaker-safe barge-in interruption**.
  3. **Hands & Safety:** macOS desktop control tools with explicit **Click + Voice** confirmation gates before risky actions, hard block on typing/reading credentials, full audit log (`actions.log`), and OS-level `Ctrl+Opt+Q` emergency stop.
  4. **Eyes:** Screen capture sent directly to Splash's vision endpoint to inspect the screen or locate and click UI elements (with automatic hiding of Jarvis's own windows during capture and a capped 5-step verify loop).
  5. **Face:** Menu-bar tray icon + compact always-on-top floating orb for unobtrusive day-to-day work, expanding with one click or voice command into the full Jarvis HUD window (live Mac stats, Splash status/effort selector, chat, voice controls, Allow/Deny cards, action log, and memory manager).
- **Incremental testability:** Stages 1–4 (Brain, Voice, Hands, Eyes) are runnable and verifiable via a standalone Python CLI before wrapping them in the Tauri Face.
- **Extensibility:** Drop-in Python tool plugin architecture with unified safety tiers and an MCP-ready `ToolProvider` boundary so future email and dev tools plug straight in.

### Non-Goals (v1)
- Implementing email integrations (Gmail/IMAP/Mail.app) or git/IDE/dev-orchestration plugins in v1 (only providing the clean extension architecture for them).
- Windows or Linux support (macOS Apple Silicon only for v1).
- Packaging a notarized standalone `.app` with a PyInstaller-bundled sidecar (deferred until workflows stabilize).
- Multi-user access or LAN/remote network exposure (strictly `127.0.0.1` loopback).
- Speaker-locked voice biometrics (can be added later if desired).

### Anti-Goals (Failure Modes Even If It Technically Works)
- **Sluggish voice loop:** Leaving Splash on its default `high` reasoning effort for simple commands ("set volume to 50%") or waiting for the entire text response before synthesizing audio.
- **Self-interrupting audio:** Plain mic VAD hearing Jarvis's own speaker output and cutting itself off mid-sentence.
- **Jarvis blocking the user or its own Eyes:** A giant opaque window covering the editor/inbox during normal work or appearing in its own screenshots.
- **Uncontrolled computer use:** Executing risky actions without explicit approval, silently reading/typing secrets, or losing the kill switch when Python is busy.
- **Heavy packaging friction:** Requiring PyInstaller/Nuitka rebuilds of the Python sidecar whenever a tool or prompt is tweaked.

---

## 3. Environment & Constraints

- **Hardware / OS:** Apple M5 Pro, 64 GB unified memory, macOS (`arm64`).
- **Local LLM Server (Splash `1.9.2`):**
  - Endpoint: `http://127.0.0.1:8001/v1` (OpenAI-compatible `/v1/chat/completions`, `/v1/models`, plus `/status`).
  - Model: `Qwen4-35B-A3B` (`unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M`), 786K context window.
  - Verified capabilities: structured OpenAI `tools`/`tool_calls`, `"vision": true` (`input_modalities: ["text", "image", "pdf"]` via standard base64 `image_url` data URLs), and `reasoning_effort` (`"low"`, `"high"`, `"xhigh"`, default `"high"`). Live tool-call benchmark at `reasoning_effort: "low"` measured ~0.26s total (~98ms TTFT, ~184 tok/s).
- **Local Toolchains:** `uv` (pinning **Python 3.12** for the sidecar; host `python3` is `3.15.2`, which breaks audio/voice wheels), `rustc 1.100.0`, `cargo`, `pnpm`, `node v26.13.1`, `xcodebuild`.
- **macOS Permissions (TCC):** Requires Microphone (Voice), Accessibility (mouse/keyboard/window control), Input Monitoring (CLI-mode kill switch fallback), and Screen Recording (Eyes). Permissions attach to the launching app/terminal in local dev mode; Jarvis must detect missing permissions explicitly and direct the user to the exact System Settings pane.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| **1. All-Python + `pywebview`** | Single Python 3.12 (`uv`) codebase with FastAPI/WebSocket and static HTML/Canvas in `pywebview`. | Fastest initial setup, but tangles macOS Cocoa main-thread UI with Python async/audio loops and offers a weaker UI base for future email/dev panels. |
| **2. Python Backend + Electron** | Python sidecar over localhost HTTP/WS + React/TS Electron app. | Strong React UI foundation, but adds Chromium RAM/build weight without native lightweight tray/orb ergonomics. |
| **3. Python Backend + SwiftUI** | Python sidecar + compiled SwiftUI `.app`. | Best native macOS polish, but splits UI work into Swift/Xcode and slows rapid iteration. |
| **4. Tauri v2 (React/TS + Rust) + Python (`uv`) Sidecar *(Chosen)*** | Thin Rust shell (`WKWebView`, tray, floating orb ↔ full HUD, OS global hotkeys, Mac telemetry, sidecar lifecycle) + React/TS HUD + Python 3.12 (`uv`) sidecar spawned directly via `uv`. | Uses toolchains already installed (`rustc`, `pnpm`, `uv`), avoids Electron bloat and PyInstaller rebuild loops, keeps the kill switch rock-solid in Rust, and gives a React/TS UI ready for future email and dev panels. |

**Decision (User Confirmed):** Approach 4 — **Tauri v2 (React/TS + Rust) + Python (`uv`) sidecar**, with **both** a compact floating orb + menu-bar icon and a one-click expandable full HUD window.

---

## 5. Architecture & Component Design

### 5.1 Repository Layout

```text
/Users/tony/Projects/Jarvis/
├── config/
│   └── settings.yaml              # Persona, wake word, Splash URL/profiles, effort defaults, audio/TTS, safety rules
├── sidecar/                       # Python 3.12 project managed by uv (pyproject.toml, uv.lock)
│   └── jarvis/
│       ├── main.py                # FastAPI + WebSocket server entrypoint (jarvis-server)
│       ├── cli.py                 # Standalone CLI runner for Stages 1-4 verification (jarvis-cli)
│       ├── config.py              # YAML settings loader + env overrides
│       ├── brain/
│       │   ├── client.py          # AsyncOpenAI client for Splash (streaming, tool calls, vision, reasoning_effort)
│       │   ├── agent.py           # Turn orchestration, memory injection, tool loop, confirmation pause/resume
│       │   └── memory.py          # SQLite store (~/.jarvis/jarvis.db): memories, sessions, messages, audit records
│       ├── voice/
│       │   ├── audio_io.py        # macOS AVAudioEngine (VoiceProcessingIO AEC) duplex mic + speaker I/O
│       │   ├── stt.py             # Local Apple Silicon STT (mlx-whisper) + VAD segmentation
│       │   ├── wake.py            # Fuzzy wake-word matcher ("Jarvis" + aliases) & 8s follow-up window
│       │   ├── tts.py             # Local neural TTS (kokoro-onnx, sentence streaming) + macOS `say` fallback
│       │   └── pipeline.py        # Voice state machine (idle/wake/listening/speaking/confirming), barge-in, metering
│       ├── tools/
│       │   ├── registry.py        # ToolProvider protocol, auto-discovery, OpenAI schema export, safety enforcement
│       │   ├── safety.py          # Confirmation gate, credential/path/command guards, actions.log writer
│       │   ├── system.py          # Time, volume, open/close app, open URL/web search, TCC permission checks
│       │   ├── input.py           # Mouse click, type_text (credential-guarded), press_shortcut, scroll
│       │   ├── files.py           # Local Markdown notes, read/write/delete file, safe-gated shell execution
│       │   ├── memory_tools.py    # remember_fact, list_memories, forget_fact
│       │   ├── eyes.py            # Multi-monitor screen capture, Retina mapping, visual inspect & 5-step click loop
│       │   └── plugins/           # Drop-in user tool modules (future email, git/dev, MCP client provider)
│       └── server/
│           ├── api.py             # REST endpoints (/health, /status, /chat, /confirm, /stop, /config, /memory, /logs)
│           └── ws.py              # WebSocket event stream (state, transcript, tokens, tool_call, confirm, audio_level)
├── apps/
│   └── desktop/                   # Tauri v2 + React + TypeScript (pnpm)
│       ├── src-tauri/             # Thin Rust shell: tray, Orb/HUD window control, global hotkeys, sysinfo, sidecar supervisor
│       └── src/                   # React HUD: OrbCanvas, OrbConfirmPopover, FullHud, ChatPanel, TelemetryRail, Drawers
└── docs/
    └── superpowers/specs/         # Design specs & implementation plans
```

### 5.2 Process Topology & Local Security
- **Sidecar Supervision:** Tauri Rust spawns `uv run --project <repo>/sidecar jarvis-server --port <port>` in its own process group and supervises its lifecycle, cleanly terminating the entire process group on quit (preventing orphaned audio/Python processes). No PyInstaller bundling during active iteration.
- **Loopback Auth:** Tauri generates a random per-launch `JARVIS_AUTH_TOKEN`, passes it to the sidecar via environment variable, and provides it to the React frontend via a Tauri IPC command. Every HTTP and WebSocket request to `127.0.0.1:<port>` requires the bearer token.
- **Standalone Mode:** Running `uv run jarvis-cli` works independently of Tauri so Stages 1–4 can each be built, exercised, and verified before touching the desktop UI.

### 5.3 Layer 1 — Brain, Persona & Memory
- **Splash Client (`brain/client.py`):** Uses `AsyncOpenAI(base_url="http://127.0.0.1:8001/v1", api_key="splash")`. Supports named model profiles in `settings.yaml` (defaulting to `Qwen4-35B-A3B` on Splash) so adding secondary local endpoints later requires only a config edit.
- **Reasoning Effort Routing:**
  - Selectable modes: `auto` (default), `low`, `high`, `xhigh`.
  - In `auto`: voice commands and quick tool turns use `low` (sub-second latency); complex coding/planning requests or explicit `/effort high` (or HUD dropdown) use `high`/`xhigh`.
  - Streams response deltas over WebSocket and flushes complete sentences to TTS immediately during voice turns.
- **Persona:** Loaded from `config/settings.yaml` (default: calm, concise, slightly dry Jarvis persona; crisp spoken answers for voice turns, richer Markdown for typed chat).
- **Persistent Memory (`brain/memory.py`):** SQLite at `~/.jarvis/jarvis.db`:
  - `memories`: explicit facts managed via `remember_fact` / `list_memories` / `forget_fact`, injected into the system prompt on every session.
  - `sessions` & `messages`: persistent conversation history across restarts.
  - `action_logs`: structured mirror of `~/.jarvis/actions.log`.

### 5.4 Layer 2 — Voice (Ears + Mouth + Speaker-Safe Barge-In)
- **Duplex Hardware-AEC Audio I/O (`voice/audio_io.py`) *(User Decision: speaker barge-in enabled)*:**
  - Uses macOS native `AVAudioEngine` with `inputNode.setVoiceProcessingEnabled(true)` (`VoiceProcessingIO`) via `PyObjC` (`pyobjc-framework-AVFoundation`), routing **both** microphone capture (input tap) and TTS playback (`AVAudioPlayerNode`) through the same `AVAudioEngine` instance.
  - Because macOS Voice Processing runs hardware/OS acoustic echo cancellation against the engine's own output, Jarvis's spoken TTS over built-in Mac speakers is cancelled from the mic stream — allowing natural voice barge-in without headphones and working identically in both CLI mode (Stage 2) and Tauri mode (Stage 5).
  - Fallback safety: if `VoiceProcessingIO` fails to initialize on an unusual audio device (e.g., virtual/aggregate device), Jarvis logs a warning, falls back cleanly to standard audio I/O, and surfaces a status note that speaker barge-in is disabled (hotkey interrupt remains active).
- **STT (`voice/stt.py`):** On-device `mlx-whisper` (Apple Silicon native) running over VAD-segmented speech chunks from the AEC-cleaned mic stream.
- **Wake Word, Follow-Up & Hotkey (`voice/wake.py`):**
  - Fuzzy wake-word matching (`"Jarvis"` + configurable aliases + phonetic/edit-distance tolerance) so slight mis-transcriptions don't silently drop commands. Emits a subtle transcript hint when speech is heard without the wake word.
  - **8-second follow-up window** after Jarvis finishes speaking so follow-up questions don't require repeating `"Jarvis"`.
  - **`Option+Space` quick-listen *(Designer Call: tap-to-listen)*:** Pressing `Option+Space` once immediately opens active listening (VAD automatically detects end-of-speech; tapping again cancels/stops). If Jarvis is speaking, tapping `Option+Space` also immediately interrupts TTS and starts listening. Registered globally in Tauri Rust (and mirrored in CLI mode).
- **TTS & Barge-In (`voice/tts.py`, `voice/pipeline.py`):**
  - Local neural TTS via `kokoro-onnx` (British male voice e.g. `bm_george`, configurable), streaming sentence-by-sentence into `AVAudioPlayerNode`, with automatic fallback to macOS `say` (`Daniel`/`Jamie`).
  - **Barge-in:** When VAD detects sustained user speech on the AEC-cleaned mic stream during `speaking` state (minimum speech duration threshold ~200ms to avoid clicks/coughs), `pipeline.py` immediately flushes `AVAudioPlayerNode`, cancels the active LLM stream, and captures the user's new utterance.
  - Publishes real-time mic/TTS RMS audio levels (~30 fps) over WebSocket to drive orb animations.

### 5.5 Layer 3 — Hands, Extensible Tool Registry & Safety
- **Extensible Tool Registry (`tools/registry.py`):**
  - All tools implement a `Tool` / `ToolProvider` protocol (`name`, `description`, `parameters` JSON schema, `safety_tier`, `execute()`).
  - Auto-discovers built-in tools plus user modules dropped into `sidecar/jarvis/tools/plugins/`. Designed so a future **MCP client provider** plugs directly into `ToolRegistry` and inherits identical safety gating, confirmation UX, and audit logging.
- **Safety Tiers & Boundaries:**
  - **`safe` (auto-executed):** `get_time`, `set_volume`, `open_app`, `open_url` / `web_search`, `take_screenshot` (inspect only), `remember_fact`, `list_memories`, `forget_fact`, `read_note`, `check_permissions`, and **`read_file` for non-sensitive paths *(Designer Call)***.
  - **`confirm` (requires explicit approval before execution; 60s timeout auto-denies):** `close_app`, `mouse_click`, `type_text`, `press_shortcut`, `scroll`, `write_note`, `write_file`, `delete_file`, `run_shell`, visual click actions, and any future external-effect tools (sending emails/messages, installs, payments).
  - **`blocked` (hard-refused before execution or confirmation):**
    - Typing passwords, API keys, tokens, or credit card numbers (regex + heuristic detector in `safety.py` + secure-input/password-manager window check).
    - **Sensitive path denylist *(Designer Call)*:** `read_file`, `write_file`, and `delete_file` hard-refuse `~/.ssh/*`, `~/.aws/*`, `~/.gnupg/*`, `~/.config/gh/*`, `.env` / `.env.*`, `*.pem`, `*.key`, macOS Keychain DBs, and browser profile/credential stores (configurable in `settings.yaml`).
    - **Catastrophic shell blocklist *(Designer Call)*:** `run_shell` hard-refuses privilege escalation (`sudo`, `doas`, `su`) and catastrophic destructive patterns (`rm -rf /`, `rm -rf ~`, disk formatting, piping remote scripts to shell).
- **Notes Storage *(Designer Call)*:** `read_note` / `write_note` manage local Markdown files in `~/.jarvis/notes/` (configurable in `settings.yaml`), avoiding extra macOS Automation TCC prompts while staying transparent and editor/git-friendly. Apple Notes.app can be added as a plugin later.
- **Click + Voice Confirmation Flow *(User Decision)*:**
  - When a `confirm`-tier tool is invoked, the agent loop pauses and emits a `confirm_request` event (with unique `request_id`, tool name, plain-English summary, exact arguments, and 60s expiry).
  - **UI path:** In **Floating Orb mode**, a compact **Allow / Deny popover card** automatically pops out adjacent to the Orb (without forcing the full HUD open). In **Full HUD mode**, the Allow / Deny card renders inline in the chat panel. In **CLI mode**, it prompts `Allow? [y/n]`.
  - **Voice path:** Simultaneously, Jarvis speaks a concise prompt (e.g., *"Confirm: run shell command `ls -la`?"*) and enters the `awaiting_confirmation` voice state (protected by AEC so the spoken prompt doesn't self-trigger).
    - Clear affirmative phrases (`"yes"`, `"allow"`, `"confirm"`, `"proceed"`, `"go ahead"`) approve; clear negatives (`"no"`, `"deny"`, `"cancel"`, `"stop"`) deny.
    - **Strictness guard:** Ambiguous or low-confidence transcripts never approve (Jarvis replies *"Didn't catch that — say allow, deny, or click the button"*). For destructive tools (`delete_file`, `run_shell`), require `"yes, confirm"` / `"allow"` or UI click.
  - Whichever arrives first (UI click or voice) resolves the `request_id` atomically and dismisses the popover.
- **Audit Log:** Every tool attempt (allowed, denied, blocked, or failed, with secrets redacted) appends to `~/.jarvis/actions.log` (JSONL) and SQLite `action_logs`.
- **Emergency Kill Switch (`Ctrl+Opt+Q`):** Registered globally in Tauri Rust (and mirrored in CLI mode). Immediately invokes `/api/stop` (with a hard fallback to interrupt/reset active subprocesses if unresponsive), halting active tool/click loops, cancelling LLM streams, stopping TTS playback, rejecting pending confirmations, and setting state to `STOPPED` until resumed.

### 5.6 Layer 4 — Eyes (Screen Vision + Visual Clicking)
- **Window Self-Hide Protocol:** Before taking a screenshot, the sidecar sends a `hide_for_capture` request over WebSocket to Tauri, awaits confirmation + ~100ms macOS compositor settle, captures the target display, and immediately sends `restore_after_capture`.
- **Multi-Monitor & Retina Coordinate Mapping *(Designer Call)*:**
  - Targets the **display containing the currently focused application window** (falling back to the display containing the mouse cursor) via Quartz `CGWindowListCopyWindowInfo` / `CGDisplayBounds`.
  - Records the target display's exact logical bounds `(origin_x, origin_y, width, height)` in macOS points, captures that display, and resizes to a fast vision-friendly JPEG (max 1536px on the longest edge).
  - Prompts `Qwen4-35B-A3B` to return normalized `[x, y]` coordinates on a `0..1000` grid, mapping back via `logical_x = origin_x + (x / 1000.0) * width` and `logical_y = origin_y + (y / 1000.0) * height` — handling both Retina scaling and negative/offset secondary monitor origins cleanly.
- **Two Modes:**
  1. **Inspect (`safe`):** Single screenshot sent via `image_url` (`data:image/jpeg;base64,...`) to Splash to describe the screen, read errors, or inspect UI state.
  2. **Visual Act *(Designer Call: click-only loop, capped at 5 steps)*:** Captures display → asks Splash vision model for `{action: "click" | "double_click" | "right_click" | "done" | "not_found", x, y, target_description, reason}` → triggers Click + Voice `confirm` gate showing target description and logical coordinates → executes click → waits briefly (~400ms) → re-captures to verify outcome → stops on `done`, `not_found`, denial, kill switch, or max **5 steps**. Typing or keyboard shortcuts after clicking are handled by chaining `type_text` / `press_shortcut` in the main agent loop so the credential guard applies uniformly.
- **Permission Diagnostics:** Explicitly checks Screen Recording and Accessibility TCC status; if missing, speaks and displays which System Settings → Privacy & Security toggle to enable rather than failing silently on blank frames or no-op clicks.

### 5.7 Layer 5 — Face (Tauri v2 Rust Shell + React/TS HUD)
- **Menu-Bar Tray Icon:** Always available in the macOS menu bar with status indicator and menu items: `Show/Hide Orb`, `Open Full HUD`, `Toggle Voice`, `Emergency Stop (⌃⌥Q)`, `Quit Jarvis`.
- **Two Visual Modes:**

```text
  Compact Floating Orb (default)              Orb + Auto-Popped Confirmation
  ┌──────────┐                                ┌──────────┐ ┌─────────────────────────┐
  │   ╭──╮   │  ~110×110px frameless,         │   ╭──╮   │ │ ⚠ Confirm: run_shell    │
  │  ( ◉  )  │  transparent, always-on-top,   │  ( ⚠  )  │ │ Command: ls -la ~/Desk  │
  │   ╰──╯   │  draggable, audio-reactive     │   ╰──╯   │ │ [ Allow ]   [ Deny ] 48s│
  └──────────┘  click → expand Full HUD       └──────────┘ └─────────────────────────┘

  Expanded Full Jarvis HUD (~960×640px, collapsible back to Orb)
  ┌──────────────────────────────────────────────────────────────────────────────────┐
  │ ● JARVIS   Splash: Qwen4-35B-A3B [Vision ✓]   Effort: [Auto ▾]       [ ↙ Orb ]  │
  ├────────────────────┬──────────────────────────────────────┬──────────────────────┤
  │ SYSTEM             │              ╭──────╮                │ [Logs] [Memory]      │
  │ CPU   14% ████░░   │             (  ◉◉◉   )               │                      │
  │ RAM 28/64 GB       │              ╰──────╯                │ 18:10 set_volume 50  │
  │ BAT   92%          │        "Listening, sir..."           │   ✓ safe (0.12s)     │
  │                    ├──────────────────────────────────────┤ 18:11 take_screen    │
  │ PERMISSIONS        │ You: What's on my screen?            │   ✓ safe (0.94s)     │
  │ Mic        [✓]     │ Jarvis: You have VS Code open with…  │                      │
  │ Access.    [✓]     │                                      │ ───────────────────  │
  │ Screen     [✓]     │ ┌──────────────────────────────────┐ │ Saved Facts:         │
  │                    │ │ ⚠ Confirm: mouse_click (52s)     │ │ • Prefers dark mode  │
  │ CONTROLS           │ │ Click "Run Tests" at (842, 120)  │ │ • Uses uv + pnpm     │
  │ [ 🎤 Voice: ON ]   │ │        [ Allow ]   [ Deny ]      │ │                      │
  │ Opt+Space: Listen  │ └──────────────────────────────────┘ │                      │
  │ [ 🛑 Stop ⌃⌥Q ]    │ [ Type a message...          ] [Send]│                      │
  └────────────────────┴──────────────────────────────────────┴──────────────────────┘
```

- **Thin Rust Responsibilities (`apps/desktop/src-tauri/`):**
  - Spawn, monitor, and cleanly shut down the `uv` Python sidecar with random `JARVIS_AUTH_TOKEN`.
  - Menu-bar tray icon + status updates.
  - Orb ↔ Full HUD window management (always-on-top frameless transparency for Orb, auto-popping confirmation popover, and `hide_for_capture` / `restore_after_capture` hooks for Eyes).
  - OS-level global shortcuts (`Option+Space` tap-to-listen/interrupt, `Ctrl+Opt+Q` emergency stop).
  - Live Mac telemetry via Rust `sysinfo` (CPU, RAM, battery/disk) pushed to the React HUD.

### 5.8 Staged Delivery Order & 12-Behavior Acceptance Checklist *(Designer Call: enumerated)*

Build and verify one stage at a time before moving to the next:
1. **Stage 1 — Setup & Brain/Memory (CLI):** `uv` Python 3.12 scaffold, Splash client, persona, `auto`/`low`/`high` reasoning effort, SQLite memory, `jarvis-cli` text chat.
2. **Stage 2 — Voice (CLI):** `AVAudioEngine` (`VoiceProcessingIO`) AEC duplex audio, `mlx-whisper` STT + VAD, fuzzy `"Jarvis"` wake word + 8s follow-up window + `Option+Space`, `kokoro-onnx` TTS + `say` fallback, speaker-safe barge-in.
3. **Stage 3 — Hands & Safety (CLI):** `ToolRegistry` + `plugins/` discovery, macOS tools, `safe`/`confirm`/`blocked` enforcement, credential/path/shell guards, Click/CLI + Voice confirmation, `actions.log`, `Ctrl+Opt+Q` kill switch.
4. **Stage 4 — Eyes (CLI):** Multi-monitor capture + Retina coordinate mapping, Splash vision inspect + capped 5-step confirmed click loop, TCC permission diagnostics.
5. **Stage 5 — Face (Tauri v2 + React + Rust):** Thin Rust shell + React Orb & Full HUD wired to FastAPI/WebSocket, verified end-to-end against all **12 core acceptance checks**:
   1. Splash health, `Qwen4-35B-A3B` model status, and `vision: true` badge display accurately in HUD (and show offline cleanly if Splash stops).
   2. Text chat responds in persona, streams tokens, and persists memory across a full app restart (`remember that...`).
   3. Reasoning effort switches cleanly (`Auto` / `Low` / `High`) and reflects fast sub-second `low` latency on simple commands.
   4. Wake word (`"Jarvis"` + fuzzy variants) activates listening, 8-second follow-up works without repeating the wake word, and `Option+Space` triggers tap-to-listen.
   5. Speaker barge-in interrupts Jarvis mid-sentence over built-in Mac speakers without Jarvis's own TTS self-triggering VAD.
   6. `safe`-tier tool (e.g., `set_volume` or `open_app`) executes immediately without confirmation and logs to `actions.log`.
   7. `confirm`-tier tool pauses execution, pops the Allow/Deny card next to the Orb (or inline in HUD), and resolves via **either** UI click **or** spoken `"yes, allow"` / `"no, cancel"`.
   8. `blocked`-tier guard refuses typing credentials, reading denied secret paths (`.env`, `~/.ssh`), and running `sudo`/catastrophic shell commands.
   9. Emergency stop (`Ctrl+Opt+Q`) immediately halts active TTS, cancels in-flight generation/tool loops, and rejects pending confirmations even while Python is busy.
   10. Eyes Inspect (`"What's on my screen?"`) hides Jarvis's own window(s) before capture, restores them after, and accurately describes the active display's contents.
   11. Eyes Visual Act locates a visible UI button on the active display, maps Retina/multi-monitor coordinates accurately, confirms before clicking, and verifies via follow-up screenshot (capped at 5 steps).
   12. Desktop shell behaves cleanly: Menu-bar tray works, Floating Orb ↔ Full HUD expands/collapses smoothly, live Mac telemetry updates, and quitting Tauri cleanly terminates the Python sidecar with zero orphan processes.

---

## 6. Designer Calls Summary (For User Spot-Check)

The following edge-case decisions were settled in this spec without blocking on extra Q&A — flag any you'd like changed:
1. **`read_file` & `run_shell` boundaries:** `read_file` is `safe` with a hard-blocked denylist for secret paths (`~/.ssh`, `~/.aws`, `~/.gnupg`, `.env*`, `*.pem`/`*.key`, Keychain, browser credential DBs); `write_file`, `delete_file`, and `run_shell` always require `confirm` plus a blocklist for `sudo` and catastrophic shell commands.
2. **`Option+Space` mode:** Tap-to-listen (tap once to start listening with VAD endpointing, or tap during TTS to interrupt) rather than hold-to-talk.
3. **Multi-monitor Eyes targeting:** Captures the display containing the currently focused window (falling back to the cursor display) with `CGDisplayBounds` logical origin/size mapping.
4. **Visual Act scope:** Click actions only (`click`, `double_click`, `right_click`) inside the 5-step visual loop; typing and shortcuts chain through `input.py` in the main agent loop so credential guards apply uniformly.
5. **Notes storage:** Local Markdown files in `~/.jarvis/notes/` (Apple Notes.app deferred to a future plugin).
6. **Stage 5 acceptance suite:** Enumerated the 12 end-to-end verification checks explicitly in Section 5.8.

---

## 7. Left to the Builder

- Exact Canvas/WebGL2 orb shader, Tailwind/CSS styling, animations, and color tokens within the dark futuristic Jarvis aesthetic.
- Specific VAD library (`silero-vad` vs `webrtcvad`), default `mlx-whisper` checkpoint (`whisper-large-v3-turbo` vs `distil-large-v3`), and macOS input-injection backend (`pynput` vs Quartz `CGEvent`).
- Exact SQLite migration helper and internal FastAPI JSON payload schemas.
- Whether Floating Orb, Orb Confirmation Popover, and Full HUD are implemented as paired Tauri windows (toggled) or one dynamically resized window — choose whichever gives the cleanest transparent frameless `NSWindow` transitions on macOS.
