# Jarvis Local macOS Assistant Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a 100% local, privacy-preserving macOS Jarvis desktop AI assistant in `/Users/tony/Projects/Jarvis` powered by local `Qwen4-35B-A3B` on Splash (`http://127.0.0.1:8001/v1`) across all five layers (Brain/Memory, Voice with hardware AEC barge-in, Hands/Safety, Eyes, and Tauri v2 React/Rust Face).

**Architecture:** A Python 3.12 (`uv`) sidecar owns the Splash LLM client, SQLite memory/audit store, macOS `AVAudioEngine` (`VoiceProcessingIO`) duplex voice pipeline (`mlx-whisper` + `kokoro-onnx`/`say`), drop-in `ToolRegistry` with Click+Voice safety gates, multi-monitor Eyes vision loop, and a bearer-authenticated `127.0.0.1` FastAPI + WebSocket server (plus standalone `jarvis-cli` for Stages 1–4). A thin Tauri v2 Rust shell supervises the `uv` sidecar, manages the menu-bar tray, paired Orb / Confirm Popover / Full HUD windows, global shortcuts (`Option+Space`, `Ctrl+Opt+Q`), and `sysinfo` telemetry, rendering a React/TypeScript HUD.

**Tech Stack:** Python 3.12 (`uv 0.13.9`, `openai`, `fastapi`, `uvicorn`, `pydantic`, `pyyaml`, `httpx`, `mlx-whisper`, `kokoro-onnx`, `sounddevice`, `pyobjc-framework-AVFoundation`, `pyobjc-framework-Quartz`, `pyobjc-framework-ApplicationServices`, `Pillow`, `pytest`), Rust (`rustc 1.100.0`, `tauri` v2, `tauri-plugin-global-shortcut`, `sysinfo`, `reqwest`, `rand`, `libc`), Frontend (`pnpm 12.21.0`, `React 19`, `TypeScript`, `Vite`, `Tailwind CSS`, `Vitest`).

**Spec:** `docs/superpowers/specs/2026-12-30-jarvis-local-assistant-design.md`

## Global Constraints

- Platform: macOS Apple Silicon (`arm64`, M5 Pro 64 GB RAM).
- Python runtime: Pin `>=3.12,<3.13` via `uv` (`uv sync --python 3.12` installs Python 3.12 automatically; host default is `3.15.2`).
- LLM backend: Local Splash `1.9.2` at `http://127.0.0.1:8001/v1`, model `Qwen4-35B-A3B` (`vision: true`, OpenAI `tools`/`tool_calls`, `reasoning_effort` in `{"low","high","xhigh"}`). Zero cloud keys.
- Loopback security: Sidecar binds strictly to `127.0.0.1` and requires per-launch `JARVIS_AUTH_TOKEN` on every `/api/*` and `/ws` request.
- Sidecar supervision: Tauri spawns `uv run --project <repo>/sidecar jarvis-server --port <port>` in its own process group (`setpgid`) and terminates `-pgid` on exit (no PyInstaller bundling).
- Data dir: `~/.jarvis/` (`jarvis.db`, `actions.log`, `notes/`), overrideable via `JARVIS_DATA_DIR`.
- Audio I/O: macOS `AVAudioEngine` (`VoiceProcessingIO` hardware AEC) for duplex mic + TTS playback, falling back cleanly with `aec_active = False` if unavailable.
- Confirmations: Click + Voice approval on `confirm`-tier tools (auto-popping Orb popover / inline HUD card / CLI + AEC-protected `AWAITING_CONFIRMATION` voice state), 60s auto-deny timeout.
- Hotkeys: `Option+Space` = tap-to-listen / interrupt TTS; `Ctrl+Opt+Q` = OS-level emergency kill switch.
- Thin Rust shell: Business logic lives in Python; Rust handles only sidecar lifecycle, tray, Orb/Confirm/HUD windows, global hotkeys, and `sysinfo` telemetry.

## Review Focus

1. **Splash unreachable or vision disabled mid-session:** Splash offline/5xx or `vision: false` -> Brain/Eyes return a graceful spoken/UI error without crashing, and `/api/status` reports `splash.online = false` / `vision = false`. *(Pinned in Task 2 & Task 8)*
2. **Symlink / `..` traversal bypassing sensitive-path denylist:** Symlink or relative path resolving to `~/.ssh/*`, `.env*`, `*.pem`/`*.key` -> `SafetyGuard.check_path_access()` resolves `Path.expanduser().resolve(strict=False)` before matching and returns `BLOCKED`. *(Pinned in Task 5)*
3. **Confirmation race (Click vs. Voice vs. 60s timeout):** Concurrent UI click and voice decision (or expiry) -> `ConfirmationManager.resolve()` is atomic first-writer-wins; duplicate/late resolutions return `False` and never double-execute. *(Pinned in Task 5)*
4. **Short mic noise (<200ms) or ambiguous voice confirmation:** Transient noise during TTS never triggers barge-in; ambiguous utterances (`"maybe"`, `"hmm"`) never approve a confirmation (re-prompt instead). *(Pinned in Task 4)*
5. **Negative-origin multi-monitor Retina mapping & self-capture error recovery:** Secondary monitor left/above main display (negative `origin_x`/`origin_y`) maps `0..1000` points accurately into logical coordinates, and `EyesToolProvider` always calls `restore_after_capture()` in `finally` even on capture error. *(Pinned in Task 7)*

---

### Task 1: Sidecar Scaffold, Config Loader & SQLite Memory Store (Stage 1a)

**Files:**
- Create: `.gitignore`, `config/settings.yaml`, `sidecar/pyproject.toml`, `sidecar/jarvis/__init__.py`, `sidecar/jarvis/config.py`, `sidecar/jarvis/brain/__init__.py`, `sidecar/jarvis/brain/memory.py`
- Test: `sidecar/tests/test_config_memory.py`

**Interfaces:**
- Consumes: None.
- Produces: `Settings` (Pydantic model), `load_settings(config_path: Path | None = None) -> Settings`, `MemoryFact(id, content, created_at)`, `ActionLogEntry(id, timestamp, tool_name, safety_tier, decision, status, duration_ms, args_redacted, summary)`, `MemoryStore(db_path: Path)` (`add_memory`, `list_memories`, `delete_memory`, `create_session`, `append_message`, `get_messages`, `record_action`, `list_actions`).

- [ ] **Step 1: Create `.gitignore`, `config/settings.yaml`, and `sidecar/pyproject.toml`**
  Pin `requires-python = ">=3.12,<3.13"` with entrypoints `jarvis-cli = "jarvis.cli:main"` and `jarvis-server = "jarvis.main:main"`. Populate `config/settings.yaml` with spec defaults: Splash `http://127.0.0.1:8001/v1`, model `Qwen4-35B-A3B`, `effort_mode: "auto"`, Jarvis persona, wake word `"jarvis"` + aliases, `followup_seconds: 8.0`, `barge_in_min_speech_ms: 200`, `stt_model: "mlx-community/whisper-large-v3-turbo"`, `tts_voice: "bm_george"`, `tts_fallback_voice: "Daniel"`, `confirm_timeout_seconds: 60`, `denied_path_patterns`, `blocked_shell_patterns`, and `data_dir: "~/.jarvis"`.
- [ ] **Step 2: Sync Python 3.12 environment**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv sync --python 3.12`
  Expected: Installs Python 3.12 venv and locks `sidecar/uv.lock` (exit 0).
- [ ] **Step 3: Write failing tests in `sidecar/tests/test_config_memory.py`**
  Test `test_load_settings_defaults_and_env_override` (verifies `JARVIS_DATA_DIR`, Splash URL/model, `followup_seconds == 8.0`, `confirm_timeout_seconds == 60`) and `test_memory_store_persists_facts_sessions_and_actions` (adds fact/messages/action, reopens SQLite DB, asserts persistence and `delete_memory`).
- [ ] **Step 4: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_config_memory.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 5: Implement `sidecar/jarvis/config.py` and `sidecar/jarvis/brain/memory.py`**
  `config.py`: Pydantic `Settings` + `load_settings()` honoring `JARVIS_DATA_DIR`, `JARVIS_SPLASH_URL`, `JARVIS_MODEL`, exposing `db_path`, `actions_log_path`, `notes_dir`. `memory.py`: SQLite WAL store creating `memories`, `sessions`, `messages`, `action_logs`.
- [ ] **Step 6: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_config_memory.py -v`
  Expected: 2 passed.
- [ ] **Step 7: Commit**
  `git add .gitignore config/settings.yaml sidecar/pyproject.toml sidecar/uv.lock sidecar/jarvis sidecar/tests/test_config_memory.py && git commit -m "feat(sidecar): scaffold Python 3.12 project, config loader, and SQLite memory store"`

---

### Task 2: Splash Brain Client, Effort Router, Agent Loop & Stage 1 CLI (Stage 1b)

**Files:**
- Create: `sidecar/jarvis/brain/client.py`, `sidecar/jarvis/brain/agent.py`, `sidecar/jarvis/cli.py`
- Test: `sidecar/tests/test_brain_agent.py`

**Interfaces:**
- Consumes: `Settings`, `MemoryStore` (Task 1).
- Produces: `SplashStatus(online, model, vision, reasoning_efforts, error=None)`, `ToolCallRequest(id, name, arguments_json)`, `ChatChunk(delta_text, reasoning_delta, tool_calls)`, `SplashClient(settings)` (`check_health`, `stream_chat`, `complete_vision`), `resolve_effort(mode, user_text, input_source) -> str`, `Agent(client, memory, settings, registry=None)` (`run_turn`, `set_effort_mode`, `cancel`).

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_brain_agent.py`**
  - `test_effort_router_uses_low_for_voice_and_high_for_deep_prompts`: asserts `auto`+voice -> `"low"`, `auto`+coding/planning text -> `"high"`, explicit `"low"`/`"xhigh"` respected.
  - `test_agent_injects_memories_streams_and_persists_turn`: fake streaming client verifies memory injected into system prompt, `on_delta` receives chunks, session persists user+assistant messages.
  - `test_splash_unreachable_returns_graceful_status_and_reply` *(Review Focus #1)*: unreachable port `19999` yields `SplashStatus(online=False, vision=False, error=...)` and graceful offline reply without raising.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_brain_agent.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `client.py`, `agent.py`, and `cli.py`**
  `client.py`: `AsyncOpenAI(base_url=settings.splash.base_url, api_key="splash")`, passes `extra_body={"reasoning_effort": effort}`, queries `/v1/models` in `check_health()`, sends OpenAI `image_url` base64 JPEGs in `complete_vision()`. `agent.py`: `resolve_effort()`, memory-injected system prompt, streaming turn loop with `asyncio.Event` cancellation, graceful error handling when Splash is down. `cli.py`: `jarvis-cli` supporting `/effort`, `/memories`, `/quit`.
- [ ] **Step 4: Run unit tests + live Splash health check**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_brain_agent.py -v`
  Expected: 3 passed; live `check_health()` against `127.0.0.1:8001` reports `online=True, vision=True`.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/brain/client.py sidecar/jarvis/brain/agent.py sidecar/jarvis/cli.py sidecar/tests/test_brain_agent.py && git commit -m "feat(brain): add Splash client, effort routing, agent loop, and Stage 1 CLI"`

---

### Task 3: Hardware-AEC Audio I/O (`AVAudioEngine`), Local STT & Local TTS (Stage 2a)

**Files:**
- Create: `sidecar/jarvis/voice/__init__.py`, `sidecar/jarvis/voice/audio_io.py`, `sidecar/jarvis/voice/stt.py`, `sidecar/jarvis/voice/tts.py`
- Test: `sidecar/tests/test_voice_engines.py`

**Interfaces:**
- Consumes: `Settings` (Task 1).
- Produces: `AudioIO` protocol (`aec_active: bool`, `start_capture(on_frame)`, `stop_capture()`, `play_pcm(pcm_f32, sample_rate)`, `stop_playback()`, `is_playing() -> bool`), `AVAudioEngineIO`, `SoundDeviceAudioIO`, `create_audio_io() -> AudioIO`, `SpeechSegmenter`, `LocalSTT(model_name)` (`transcribe(pcm_f32, sample_rate=16000) -> str`), `SentenceBuffer` (`feed(delta) -> list[str]`, `flush() -> str | None`), `LocalTTS(voice, fallback_voice, enable_kokoro=True)` (`synthesize(text) -> tuple[np.ndarray, int]`, `stop()`).

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_voice_engines.py`**
  - `test_sentence_buffer_streams_complete_sentences`: splits on `.`, `?`, `!` without breaking abbreviations/decimals, flushes remainder.
  - `test_tts_falls_back_to_macos_say_when_kokoro_unavailable`: returns non-empty `float32` numpy PCM and `sr >= 16000` via macOS `say` decoded to PCM.
  - `test_create_audio_io_falls_back_cleanly_when_aec_fails`: monkeypatching `AVAudioEngineIO` to raise returns fallback with `aec_active is False`.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_voice_engines.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `audio_io.py`, `stt.py`, and `tts.py`**
  `audio_io.py`: PyObjC `AVAudioEngine` with `inputNode.setVoiceProcessingEnabled_error_(True, None)` and `AVAudioPlayerNode` attached to the same engine (16kHz mono float32 capture tap + RMS level + instant `player_node.stop()`), plus `SoundDeviceAudioIO` fallback. `stt.py`: lazy-loaded `mlx_whisper.transcribe` + VAD `SpeechSegmenter`. `tts.py`: `SentenceBuffer`, `kokoro-onnx` synthesizer with macOS `/usr/bin/say --data-format=LEF32@22050 -o <tmp.wav>` PCM fallback so all playback routes through `AVAudioEngine` AEC.
- [ ] **Step 4: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_voice_engines.py -v`
  Expected: 3 passed.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/voice/__init__.py sidecar/jarvis/voice/audio_io.py sidecar/jarvis/voice/stt.py sidecar/jarvis/voice/tts.py sidecar/tests/test_voice_engines.py && git commit -m "feat(voice): add AVAudioEngine VoiceProcessingIO AEC, local STT, and local TTS"`

---

### Task 4: Fuzzy Wake Word, Voice Pipeline State Machine & Speaker Barge-In (Stage 2b)

**Files:**
- Create: `sidecar/jarvis/voice/wake.py`, `sidecar/jarvis/voice/pipeline.py`
- Modify: `sidecar/jarvis/cli.py` (add `--voice` and `/listen` diagnostic)
- Test: `sidecar/tests/test_voice_pipeline.py`

**Interfaces:**
- Consumes: `AudioIO`, `LocalSTT`, `LocalTTS`, `SentenceBuffer` (Task 3); `Settings` (Task 1).
- Produces: `WakeMatch(matched, command_text, raw_text)`, `WakeWordMatcher(wake_word, aliases, max_distance=2)` (`match(transcript) -> WakeMatch`), `VoiceState` (`IDLE`, `LISTENING`, `THINKING`, `SPEAKING`, `AWAITING_CONFIRMATION`, `STOPPED`), `parse_voice_confirmation(transcript, destructive=False) -> bool | None`, `VoicePipeline(...)` (`start`, `stop`, `set_enabled`, `trigger_listen`, `speak_stream`, `interrupt`, `enter_confirmation`, `exit_confirmation`, `handle_audio_frame`).

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_voice_pipeline.py`**
  - `test_fuzzy_wake_word_matches_variants_and_extracts_command`: matches `"Hey Jarvis, set volume to 50"`, `"Jarvas what time is it"`, rejects non-wake text.
  - `test_voice_confirmation_parser_rejects_ambiguous_utterances` *(Review Focus #4)*: `"yes, allow"` -> `True`, `"no, cancel"` -> `False`, `"maybe later"` / `"hmm okay"` -> `None`, destructive `"yeah"` -> `None`, destructive `"yes confirm"` -> `True`.
  - `test_barge_in_ignores_short_noise_and_interrupts_on_sustained_speech` *(Review Focus #4)*: during `SPEAKING` with `aec_active=True`, 100ms loud frame does NOT call `stop_playback()`; >=200ms sustained speech DOES call `stop_playback()` and transitions to `LISTENING`.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_voice_pipeline.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `wake.py`, `pipeline.py`, and update `cli.py`**
  `wake.py`: Levenshtein matching on leading 1–3 tokens stripping `"hey"` + wake word; strict `parse_voice_confirmation()`. `pipeline.py`: full state machine, 8-second follow-up window after `SPEAKING`, 200ms sustained-speech barge-in (gated on `audio_io.aec_active`), 30fps RMS `audio_level` events, `trigger_listen()` (`Option+Space` tap-to-listen / tap-to-interrupt), `enter_confirmation()` speaking prompt and listening for voice confirm. `cli.py`: add `--voice` & `/listen`.
- [ ] **Step 4: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_voice_pipeline.py -v`
  Expected: 3 passed.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/voice/wake.py sidecar/jarvis/voice/pipeline.py sidecar/jarvis/cli.py sidecar/tests/test_voice_pipeline.py && git commit -m "feat(voice): add fuzzy wake word, voice state machine, and AEC speaker barge-in"`

---

### Task 5: Safety Engine, Atomic Confirmation Gate, Audit Logger & Tool Registry (Stage 3a)

**Files:**
- Create: `sidecar/jarvis/tools/__init__.py`, `sidecar/jarvis/tools/safety.py`, `sidecar/jarvis/tools/registry.py`, `sidecar/jarvis/tools/plugins/__init__.py`
- Test: `sidecar/tests/test_safety_registry.py`

**Interfaces:**
- Consumes: `Settings`, `MemoryStore`, `ActionLogEntry` (Task 1).
- Produces: `SafetyTier` (`SAFE`, `CONFIRM`, `BLOCKED`), `ConfirmRequest(request_id, tool_name, summary, args_redacted, destructive, expires_at)`, `SafetyGuard(settings)` (`check_text_for_secrets`, `check_path_access`, `check_shell_command`, `redact_args`), `ConfirmationManager(timeout_seconds, on_request)` (`request`, `resolve(request_id, approved, source) -> bool`, `cancel_all`), `AuditLogger(log_path, memory)`, `Tool`, `ToolProvider`, `ToolRegistry(safety_guard, confirm_mgr, audit_logger)` (`register_tool`, `register_provider`, `discover_plugins`, `openai_schemas`, `execute`).

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_safety_registry.py`**
  - `test_safety_guard_blocks_symlinks_traversal_secrets_and_sudo` *(Review Focus #2)*: symlink to `.env`, `~/.ssh/id_rsa`, `sub/../.env`, API key `sk-proj-...`, credit card `4111-1111-1111-1111`, `sudo ...`, `rm -rf ~` all blocked; normal `notes.md` and `ls -la ~/Desktop` allowed.
  - `test_confirmation_manager_atomic_first_writer_wins_and_timeout` *(Review Focus #3)*: first `resolve(req_id, True, "ui_click")` returns `True`, concurrent `resolve(req_id, False, "voice")` returns `False`, and unconfirmed request times out returning `(False, "timeout")`.
  - `test_registry_enforces_tiers_and_writes_audit_log`: executes `SAFE` tool, verifies JSONL written to `actions.log` and mirrored in `MemoryStore`.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_safety_registry.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `safety.py` and `registry.py`**
  `safety.py`: resolve paths with `Path(p).expanduser().resolve(strict=False)` before denylist matching; secret/card regex+Luhn detector; shell blocklist; atomic `ConfirmationManager` with `asyncio.Future` + `cancel_all()`; JSONL + SQLite `AuditLogger`. `registry.py`: `Tool`/`ToolProvider` protocol, OpenAI tool schema export, `discover_plugins()` loading `plugins/*.py` modules exporting `get_provider()`, uniform safety gating + timing + auditing.
- [ ] **Step 4: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_safety_registry.py -v`
  Expected: 3 passed.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/tools/__init__.py sidecar/jarvis/tools/safety.py sidecar/jarvis/tools/registry.py sidecar/jarvis/tools/plugins/__init__.py sidecar/tests/test_safety_registry.py && git commit -m "feat(tools): add safety guards, atomic confirmation gate, audit logger, and plugin registry"`

---

### Task 6: Built-In macOS Hands Tools & Agent Tool-Calling Loop (Stage 3b)

**Files:**
- Create: `sidecar/jarvis/tools/system.py`, `sidecar/jarvis/tools/input.py`, `sidecar/jarvis/tools/files.py`, `sidecar/jarvis/tools/memory_tools.py`
- Modify: `sidecar/jarvis/brain/agent.py`, `sidecar/jarvis/cli.py`
- Test: `sidecar/tests/test_tools_hands.py`

**Interfaces:**
- Consumes: `Tool`, `ToolProvider`, `SafetyTier`, `SafetyGuard`, `ToolRegistry` (Task 5); `MemoryStore` (Task 1); `Agent` (Task 2).
- Produces: `PermissionStatus(microphone, accessibility, screen_recording)`, `check_macos_permissions() -> PermissionStatus`, `SystemToolProvider`, `InputToolProvider`, `FilesToolProvider`, `MemoryToolProvider`.

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_tools_hands.py`**
  - `test_notes_and_file_tools_respect_safety_boundaries`: `write_note`/`read_note` store Markdown in `settings.notes_dir`; `read_file("~/.ssh/id_rsa")` blocked; `run_shell("sudo ls")` blocked; `remember_fact`/`list_memories` persist.
  - `test_input_type_text_blocks_credentials_before_confirmation`: `type_text` with `sk-proj-...` returns blocked refusal without triggering `ConfirmationManager`.
  - `test_agent_executes_tool_calls_and_respects_cancel`: fake client emitting a tool call executes via `ToolRegistry` and returns final assistant response.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_tools_hands.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `system.py`, `input.py`, `files.py`, `memory_tools.py`, and wire `agent.py` + `cli.py`**
  - `system.py`: `get_time`, `set_volume` (`osascript`), `open_app` (`open -a`), `close_app` (`confirm`), `open_url`, `web_search`, `check_permissions` (`CGPreflightScreenCaptureAccess`, `AXIsProcessTrusted`, `AVCaptureDevice`).
  - `input.py`: Quartz `CGEvent` `mouse_click`, `scroll`, `press_shortcut`, and credential-guarded `type_text` (all `confirm`, clear Accessibility message if untrusted).
  - `files.py`: `read_note` (`safe`), `write_note` (`confirm`), `read_file` (`safe` + denylist), `write_file` (`confirm` + denylist), `delete_file` (`confirm`, `destructive=True` + denylist), `run_shell` (`confirm`, `destructive=True` + blocklist + 30s timeout).
  - `memory_tools.py`: `remember_fact`, `list_memories`, `forget_fact` (`safe`).
  - `agent.py` & `cli.py`: multi-round tool loop (max 8 rounds, abortable via `cancel()`), CLI `[y/n]` confirmation + `Ctrl+Opt+Q` stop handler.
- [ ] **Step 4: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_tools_hands.py tests/test_brain_agent.py -v`
  Expected: All passed.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/tools/system.py sidecar/jarvis/tools/input.py sidecar/jarvis/tools/files.py sidecar/jarvis/tools/memory_tools.py sidecar/jarvis/brain/agent.py sidecar/jarvis/cli.py sidecar/tests/test_tools_hands.py && git commit -m "feat(hands): add macOS control tools, permission diagnostics, and agent tool loop"`

---

### Task 7: Eyes — Multi-Monitor Capture, Retina Mapping & 5-Step Visual Click Loop (Stage 4)

**Files:**
- Create: `sidecar/jarvis/tools/eyes.py`
- Modify: `sidecar/jarvis/cli.py` (register `EyesToolProvider`)
- Test: `sidecar/tests/test_eyes.py`

**Interfaces:**
- Consumes: `SplashClient` (Task 2); `InputToolProvider`, `check_macos_permissions` (Task 6); `ConfirmationManager`, `ToolProvider` (Task 5).
- Produces: `DisplayGeometry(display_id, origin_x, origin_y, width, height, scale)`, `WindowVisibilityHook` (`hide_for_capture`, `restore_after_capture`), `map_normalized_point(x_norm, y_norm, geom) -> tuple[float, float]`, `EyesToolProvider` exporting `take_screenshot` (`safe`) and `visual_click` (`confirm` per step, click/double_click/right_click, max 5 steps).

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_eyes.py`**
  - `test_map_normalized_point_handles_negative_origin_and_retina` *(Review Focus #5)*: left monitor (`origin_x=-1920, width=1920`) maps `(500, 250)` -> `(-960.0, 270.0)`; 2x Retina main display (`1728x1117`) maps `(1000, 500)` -> `(1728.0, 558.5)`.
  - `test_eyes_always_restores_window_even_when_capture_fails` *(Review Focus #5)*: failing capture still invokes `["hide", "restore"]` via `try/finally`.
  - `test_visual_click_loop_confirms_clicks_and_caps_at_5_steps`: fake Splash always returning a click action executes exactly 5 confirmed clicks and stops with step-cap message.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_eyes.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `sidecar/jarvis/tools/eyes.py` and register in `cli.py`**
  Target active window's display via Quartz `CGWindowListCopyWindowInfo` / `CGDisplayBounds` (fallback cursor display -> main display); hide Jarvis windows -> wait 100ms -> capture -> resize JPEG <=1536px -> `finally` restore windows; check `CGPreflightScreenCaptureAccess()`; implement `take_screenshot` and click-only `visual_click` (`click`/`double_click`/`right_click`, capped at 5 steps, 400ms settle before verify capture).
- [ ] **Step 4: Verify tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_eyes.py -v`
  Expected: 3 passed.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/tools/eyes.py sidecar/jarvis/cli.py sidecar/tests/test_eyes.py && git commit -m "feat(eyes): add multi-monitor screen capture, Retina mapping, and 5-step visual click loop"`

---

### Task 8: FastAPI Server, WebSocket Event Bus & Loopback Bearer Auth (Stage 4.5)

**Files:**
- Create: `sidecar/jarvis/server/__init__.py`, `sidecar/jarvis/server/ws.py`, `sidecar/jarvis/server/api.py`, `sidecar/jarvis/main.py`
- Test: `sidecar/tests/test_server_api.py`

**Interfaces:**
- Consumes: All sidecar modules (Tasks 1–7).
- Produces:
  - `EventBus` (implements `WindowVisibilityHook` + `broadcast(event_type, payload)`)
  - `create_app(settings, auth_token, start_voice=True) -> FastAPI`
  - REST routes (bearer-gated except `GET /health`): `GET /health`, `GET /api/status`, `POST /api/chat`, `POST /api/confirm`, `POST /api/stop`, `POST /api/config/effort`, `POST /api/voice/toggle`, `POST /api/voice/listen`, `POST /api/window/capture-ack`, `GET /api/memory`, `DELETE /api/memory/{fact_id}`, `GET /api/logs`
  - `WS /ws?token=<token>` events: `state_changed`, `audio_level`, `transcript`, `token_delta`, `turn_complete`, `tool_call`, `confirm_request`, `confirm_resolved`, `hide_for_capture`, `restore_after_capture`, `splash_status`, `error`
  - `jarvis-server` entrypoint bound strictly to `127.0.0.1`.

- [ ] **Step 1: Write failing tests in `sidecar/tests/test_server_api.py`**
  - `test_bearer_auth_guards_rest_and_websocket`: `/health` 200 without auth; `/api/status` 401 without token and 200 with `Authorization: Bearer <token>` containing `splash`, `permissions`, `effort_mode`, `aec_active`.
  - `test_emergency_stop_endpoint_cancels_pending_confirmations`: `POST /api/stop` returns `{"state": "stopped"}` and cancels pending confirmations.
  - `test_status_reports_splash_offline_cleanly` *(Review Focus #1)*: unreachable Splash reports `splash.online is False` with HTTP 200.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/test_server_api.py -v`
  Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `ws.py`, `api.py`, and `main.py`**
  Validate `JARVIS_AUTH_TOKEN` via `hmac.compare_digest` on all `/api/*` and `/ws` connections; implement `hide_for_capture()` ack future (2s timeout so headless mode never hangs); wire Click + Voice confirmation so UI click or voice decision resolves `ConfirmationManager` atomically and broadcasts `confirm_resolved`; shut down audio cleanly on SIGTERM/SIGINT.
- [ ] **Step 4: Run full sidecar test suite**
  Run: `cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest tests/ -v`
  Expected: All sidecar tests pass.
- [ ] **Step 5: Commit**
  `git add sidecar/jarvis/server sidecar/jarvis/main.py sidecar/tests/test_server_api.py && git commit -m "feat(server): add bearer-authenticated localhost FastAPI and WebSocket sidecar server"`

---

### Task 9: Tauri v2 + Rust Thin Shell (Sidecar Supervisor, Tray, Windows, Hotkeys & Telemetry) (Stage 5a)

**Files:**
- Create: `apps/desktop/package.json`, `apps/desktop/tsconfig.json`, `apps/desktop/vite.config.ts`, `apps/desktop/index.html`, `apps/desktop/src-tauri/Cargo.toml`, `apps/desktop/src-tauri/build.rs`, `apps/desktop/src-tauri/tauri.conf.json`, `apps/desktop/src-tauri/capabilities/default.json`, `apps/desktop/src-tauri/src/main.rs`, `apps/desktop/src-tauri/src/lib.rs`, `apps/desktop/src-tauri/src/sidecar.rs`, `apps/desktop/src-tauri/src/windows.rs`, `apps/desktop/src-tauri/src/hotkeys.rs`, `apps/desktop/src-tauri/src/telemetry.rs`

**Interfaces:**
- Consumes: `uv run --project <repo>/sidecar jarvis-server --port <port>` and REST `/health`, `/api/voice/listen`, `/api/stop` (Task 8).
- Produces Tauri IPC commands: `get_sidecar_connection() -> { base_url, ws_url, token }`, `set_window_mode(mode: "orb" | "hud")`, `set_confirm_popover_visible(visible: bool)`, `hide_for_capture()`, `restore_after_capture()`, `get_system_telemetry() -> TelemetrySnapshot`, `trigger_emergency_stop()`.

- [ ] **Step 1: Scaffold `apps/desktop` (`pnpm`, Vite/React/TS/Tailwind/Vitest) and `src-tauri` (Tauri v2)**
  Define three paired windows in `tauri.conf.json`: `orb` (`120x120`, transparent, frameless, always-on-top, visible, `/?view=orb`), `confirm` (`320x160`, transparent, frameless, always-on-top, hidden, `/?view=confirm`), `hud` (`960x640`, hidden, `/?view=hud`).
- [ ] **Step 2: Write failing Rust unit tests in `sidecar.rs` and `telemetry.rs`**
  `test_generate_auth_token_is_64_hex_chars()`, `test_build_uv_command_passes_port_and_token()`, `test_telemetry_snapshot_reads_positive_ram()`.
- [ ] **Step 3: Verify `cargo test` fails**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop/src-tauri && cargo test`
  Expected: FAIL (unimplemented functions).
- [ ] **Step 4: Implement `sidecar.rs`, `windows.rs`, `hotkeys.rs`, `telemetry.rs`, and `lib.rs`**
  - `sidecar.rs`: bind ephemeral free loopback port, generate 256-bit hex token, spawn `uv run --project <sidecar> jarvis-server --port <port>` with `pre_exec` `libc::setpgid(0, 0)`, wait for `/health`, kill `-pgid` (`SIGTERM` then `SIGKILL` after 2s) in `Drop` & `RunEvent::Exit`.
  - `windows.rs`: toggle `orb` ↔ `hud`, position `confirm` adjacent to `orb`, save/restore visibility state across `hide_for_capture` / `restore_after_capture`.
  - `hotkeys.rs`: register `Alt+Space` (`POST /api/voice/listen`) and `Ctrl+Alt+Q` (`POST /api/stop`).
  - `telemetry.rs`: CPU %, RAM used/total GB (`sysinfo`), macOS battery % (`pmset -g batt`).
  - `lib.rs`: macOS menu-bar tray (`Show/Hide Orb`, `Open Full HUD`, `Toggle Voice`, `Emergency Stop (⌃⌥Q)`, `Quit Jarvis`) and IPC commands.
- [ ] **Step 5: Verify Rust tests pass**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop/src-tauri && cargo test`
  Expected: All Rust unit tests pass.
- [ ] **Step 6: Commit**
  `git add apps/desktop && git commit -m "feat(desktop): add Tauri v2 Rust shell with sidecar supervisor, tray, windows, hotkeys, and telemetry"`

---

### Task 10: React/TS Sidecar Client, Audio-Reactive Floating Orb & Confirm Popover (Stage 5b)

**Files:**
- Create: `apps/desktop/src/lib/types.ts`, `apps/desktop/src/lib/client.ts`, `apps/desktop/src/hooks/useJarvis.ts`, `apps/desktop/src/components/OrbCanvas.tsx`, `apps/desktop/src/components/OrbConfirmPopover.tsx`, `apps/desktop/src/windows/OrbWindow.tsx`, `apps/desktop/src/windows/ConfirmWindow.tsx`, `apps/desktop/src/App.tsx`, `apps/desktop/src/main.tsx`, `apps/desktop/src/index.css`
- Test: `apps/desktop/src/lib/client.test.ts`, `apps/desktop/src/components/OrbConfirmPopover.test.tsx`

**Interfaces:**
- Consumes: Tauri IPC commands (Task 9); REST + WS events (Task 8).
- Produces: `JarvisClient`, `useJarvis()`, `OrbCanvas({ state, audioLevel, size })`, `OrbConfirmPopover({ request, onResolve })`.

- [ ] **Step 1: Install frontend deps and write failing Vitest tests**
  Run `cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm install`.
  In `client.test.ts`: assert bearer header sent on REST calls and `hide_for_capture` WS event invokes Tauri hide callback then POSTs `/api/window/capture-ack`.
  In `OrbConfirmPopover.test.tsx`: assert tool name, args, and countdown render; clicking `Allow` calls `onResolve(id, true)`; clicking `Deny` calls `onResolve(id, false)`.
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm test --run`
  Expected: FAIL (missing modules).
- [ ] **Step 3: Implement client, hook, Orb, Confirm Popover, and view router**
  `OrbCanvas.tsx`: HTML5 Canvas core animating `idle`, `listening`, `thinking`, `speaking`, `awaiting_confirmation`, and `stopped`/`offline` with 30fps `audioLevel`. `OrbWindow.tsx`: draggable orb expanding to Full HUD on click. `ConfirmWindow.tsx`: auto-shown adjacent to Orb on `confirm_request`, hidden on `confirm_resolved`.
- [ ] **Step 4: Verify Vitest and TypeScript pass**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm test --run && pnpm tsc --noEmit`
  Expected: All tests pass, 0 TS errors.
- [ ] **Step 5: Commit**
  `git add apps/desktop/src apps/desktop/package.json apps/desktop/pnpm-lock.yaml && git commit -m "feat(ui): add Jarvis client, audio-reactive floating orb, and confirmation popover"`

---

### Task 11: Expanded Full Jarvis HUD (Header, Telemetry Rail, Chat, Inline Confirm & Drawers) (Stage 5c)

**Files:**
- Create: `apps/desktop/src/windows/HudWindow.tsx`, `apps/desktop/src/components/HudHeader.tsx`, `apps/desktop/src/components/TelemetryRail.tsx`, `apps/desktop/src/components/ChatPanel.tsx`, `apps/desktop/src/components/ConfirmCard.tsx`, `apps/desktop/src/components/SideDrawer.tsx`
- Modify: `apps/desktop/src/App.tsx` (route `?view=hud` -> `HudWindow`)
- Test: `apps/desktop/src/components/HudWindow.test.tsx`

**Interfaces:**
- Consumes: `useJarvis`, `OrbCanvas`, `types` (Task 10); `get_system_telemetry`, `set_window_mode` (Task 9).
- Produces: Complete Expanded Full Jarvis HUD matching Spec Section 5.7.

- [ ] **Step 1: Write failing tests in `apps/desktop/src/components/HudWindow.test.tsx`**
  Assert `HudHeader` shows `Qwen4-35B-A3B`, `[Vision ✓]` / `Offline`, effort dropdown (`Auto`/`Low`/`High`/`XHigh`), and `Orb` collapse button; `TelemetryRail` shows CPU/RAM/Battery, TCC pills (`Mic`, `Access.`, `Screen`), Voice toggle, and Stop (`⌃⌥Q`); `ChatPanel` streams messages and displays inline `ConfirmCard`; `SideDrawer` switches `Logs` and `Memory` (with delete fact).
- [ ] **Step 2: Verify tests fail**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm test --run`
  Expected: FAIL (`HudWindow` not found).
- [ ] **Step 3: Implement HUD components and wire `App.tsx`**
  Build the dark glassmorphic layout from Spec Section 5.7, polling `get_system_telemetry()` every 2s while HUD is visible, supporting Escape to collapse back to Orb, and showing System Settings guidance on red TCC pills.
- [ ] **Step 4: Verify Vitest and Vite production build pass**
  Run: `cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm test --run && pnpm build`
  Expected: All tests pass, `vite build` succeeds cleanly.
- [ ] **Step 5: Commit**
  `git add apps/desktop/src && git commit -m "feat(ui): add full Jarvis HUD with telemetry rail, streaming chat, inline confirmations, and drawers"`

---

### Task 12: End-to-End 12-Behavior Acceptance Suite & Usage Docs (Stage 5d)

**Files:**
- Create: `sidecar/tests/test_e2e_acceptance.py`, `README.md`

**Interfaces:**
- Consumes: Full sidecar server (`create_app`) and Tauri desktop app (`apps/desktop`).
- Produces: Automated verification covering all 12 acceptance behaviors from Spec Section 5.8 + quick-start/permissions/plugin guide in `README.md`.

- [ ] **Step 1: Write `sidecar/tests/test_e2e_acceptance.py`**
  Cover all 12 Spec Section 5.8 checks end-to-end against `create_app()` (with deterministic stubs + an optional `@pytest.mark.live_splash` test against `127.0.0.1:8001`): (1) Splash online/vision & offline status, (2) persona + streaming + memory persistence across restart, (3) effort switch (`auto`/`low`/`high`/`xhigh`), (4) fuzzy wake word + 8s follow-up + `/api/voice/listen`, (5) AEC barge-in ignoring <200ms noise & interrupting on >=200ms speech, (6) `safe` tool auto-exec + `actions.log`, (7) `confirm` tool resolving via UI click & voice first-writer-wins, (8) `blocked` refusal for credentials/symlinks/`sudo`, (9) `/api/stop` emergency stop abort, (10) Eyes inspect `hide_for_capture` -> ack -> `restore_after_capture`, (11) Eyes visual click Retina/negative-origin mapping + 5-step cap, (12) clean sidecar teardown.
- [ ] **Step 2: Write concise `README.md`**
  Document Splash prerequisites (`127.0.0.1:8001` with vision enabled), running `jarvis-cli` (Stages 1–4), running `pnpm tauri dev` (Stage 5), macOS TCC permissions checklist, and dropping future email/dev plugins into `sidecar/jarvis/tools/plugins/`.
- [ ] **Step 3: Run full verification across Python, Rust, and Frontend**
  ```bash
  cd /Users/tony/Projects/Jarvis/sidecar && uv run pytest -v
  cd /Users/tony/Projects/Jarvis/apps/desktop/src-tauri && cargo test
  cd /Users/tony/Projects/Jarvis/apps/desktop && pnpm test --run && pnpm build
  ```
  Expected: All Python, Rust, and Vitest suites pass and Vite build succeeds with exit 0.
- [ ] **Step 4: Commit**
  `git add sidecar/tests/test_e2e_acceptance.py README.md && git commit -m "test: add 12-behavior end-to-end acceptance suite and README"`
