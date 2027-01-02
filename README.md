# Alfred — Local macOS Assistant

![Alfred: local macOS assistant](images/alfred-logo.jpeg)

Alfred is a privacy-preserving macOS (Apple Silicon) desktop assistant powered by a multimodal LLM on any OpenAI-compatible server, local by default, on-device speech (Silero VAD + `mlx-whisper` + `kokoro-onnx` / macOS `say` + `VoiceProcessingIO` AEC), safety-gated macOS control, multi-monitor Retina vision, and a Tauri v2 (Rust + React/TypeScript) Floating Orb & HUD.

## Prerequisites

- **macOS on Apple Silicon**
- **A model server** with an OpenAI-compatible API, streaming and **tool calling**. Reading the screen also needs a model that accepts images.
- **Toolchains:** `uv` (Python 3.12), `pnpm`, and `cargo` / Rust (`rustc`)

Check that the server is reachable and lists your model:

```bash
curl -s http://127.0.0.1:8001/v1/models
```

Default configuration lives in [`config/settings.yaml`](config/settings.yaml) (persona, model server, wake word, effort defaults, and safety denylists/blocklists). Change common settings in the app with the **Settings** button in the HUD or **Alfred → Settings…** (`⌘,`). Your own changes are saved separately in `~/.alfred/settings.json`, which takes priority over the defaults. Persistent memory (`alfred.db`), notes (`notes/`), and the JSONL audit log (`actions.log`) are stored under `~/.alfred/` by default.

### Using another model server

Set the address, model name and, if needed, API key in **Settings → Model**, then choose **Test connection**. You can also set `llm.base_url` and `llm.model` in `config/settings.yaml`, or `ALFRED_LLM_URL` and `ALFRED_MODEL` in the environment.

The server can be on this Mac, your network or the internet. **If it isn't on this Mac, it receives your messages and everything Alfred gives the model**, including memories, screenshots, and the contents of apps, files and emails it reads. Use an `https` address outside your own network, because `http` sends all of it, and the API key, unencrypted.

Servers differ in what they report about a model:

- **Image support and context size** are used if reported. Otherwise, set them in **Settings → Model**. An unknown context size makes Alfred keep less of a long chat.
- **Reasoning effort** is matched to the levels the server lists. If it lists none, Alfred tries the setting and stops sending it if the server refuses.

## Quick Start

### 1. Standalone CLI (Stages 1–4: Brain, Voice, Hands, Eyes)

Install sidecar dependencies and launch the text or voice CLI:

```bash
cd sidecar
uv sync --dev
uv run alfred-cli          # text chat + slash commands (/effort, /memories, /permissions, /stop)
uv run alfred-cli --voice  # adds hands-free wake word ("Alfred"), 5s follow-up, and AEC barge-in
```

### 2. Full Desktop App (Stage 5: Tauri v2 Floating Orb & HUD)

Install frontend dependencies and launch the Tauri desktop shell (which automatically spawns and supervises the Python `uv` sidecar with a per-launch loopback bearer token):

```bash
cd apps/desktop
pnpm install
pnpm tauri dev
```

### 3. Installed App

```bash
./scripts/install-macos.sh
```

This builds, signs, installs and opens `/Applications/Alfred.app`. The app contains its own copy of the Python code and default settings, so changing branches or editing files here does not affect it until you install again. Its Python environment is created on first start in `~/Library/Application Support/Alfred/venv`, which requires `uv`.

The installed app and `pnpm tauri dev` share the same data in `~/.alfred/`. Set `ALFRED_DATA_DIR` to keep development data separate.

### 4. Updates and Releases

The installed app checks GitHub for a new release shortly after it starts and then once a day. When one is available, an **Update** button appears in the HUD. Nothing is installed until you choose **Install and restart**, and Alfred waits if a coding job is running. You can also choose **Alfred → Check for Updates…**, or use the menu bar icon.

Updates need no GitHub account. Versions before 0.9.3 need the GitHub CLI, signed in with `gh auth login`.

To publish a release:

1. Raise `version` in `apps/desktop/src-tauri/tauri.conf.json` and merge it to `main`.
2. Run `./scripts/release.sh`. It runs all tests, then builds, signs and publishes. Add `--dry-run` to do everything except publish.

Releases need two things on the Mac that builds them: the "Alfred" signing identity in the Keychain, and the update signing key at `~/.tauri/alfred.key`. **Back up that key.** Without it, installed copies cannot accept new updates and need a manual reinstall.

## Hotkeys & Controls

| Shortcut | Action |
|---|---|
| `Option+Space` (standard) | Tap-to-listen (immediately starts listening, or interrupts TTS and listens) |
| `Ctrl+Opt+Q` (standard) | Global Emergency Stop (halts LLM generation, TTS playback, pending confirmations, Alfred's browser window, and running coding jobs) |

Change either in **Settings → Hotkeys**. New keys are saved in `~/.alfred/hotkeys.json` once you have pressed them and they reach Alfred. Listening can be turned off; the emergency stop can't.

Tray menu items (`Show/Hide Orb`, `Open Full HUD`, `Toggle Voice`, `Emergency Stop (⌃⌥Q)`, `Settings…`, `Check for Updates…`, `Quit Alfred`) are always available in the macOS menu bar.

## macOS Privacy & Security (TCC) Permissions

In local development mode, macOS attaches TCC permissions to the launching terminal or host app. Enable the following under **System Settings → Privacy & Security**:

- [ ] **Microphone** — Voice capture, wake word, and voice confirmation
- [ ] **Accessibility** — Using other apps, mouse clicks, keyboard shortcuts, typing, and global hotkeys (`Ctrl+Opt+Q` in CLI mode)
- [ ] **Input Monitoring** — Global key event monitoring fallback when running standalone
- [ ] **Screen Recording** — Eyes screen inspection and confirmation-gated visual clicking

Run `/permissions` in `alfred-cli` or inspect the **Permissions** panel in the Full HUD to verify live status.

## Adding Tool Plugins

Drop custom Python tool modules into [`sidecar/alfred/tools/plugins/`](sidecar/alfred/tools/plugins/) (or `~/.alfred/plugins/`) for future email, git/dev, or MCP providers. Each `.py` module (not starting with `_`) is auto-discovered on startup and should export a `get_provider()` function returning a `ToolProvider`:

```python
from alfred.tools.registry import Tool, ToolProvider
from alfred.tools.safety import SafetyTier

class MyPluginProvider:
    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="my_action",
                description="Describe what this tool does.",
                parameters={"type": "object", "properties": {}, "required": []},
                safety_tier=SafetyTier.CONFIRM,  # SAFE | CONFIRM | BLOCKED
                handler=self._handle,
            )
        ]

    def _handle(self, args: dict) -> dict:
        return {"ok": True}

def get_provider() -> ToolProvider:
    return MyPluginProvider()
```

All plugin tools automatically inherit `SafetyGuard`, Click + Voice confirmation (`CONFIRM`), and JSONL/SQLite audit logging.

## Using Websites

Ask: "Book a table for 4 on Friday at 7pm at example.com. My name is Sam, 555 0142." Alfred works in his own browser window, which stays behind your other windows. **Show window** in the HUD brings it forward, and clicking in the page takes over.

- **Nothing is sent without your approval.** You see every value in a form first, and can change it.
- **Some things are always yours:** passwords, codes, card details, the button that pays, and proving you're human. Alfred fills in the rest and asks you to finish.
- **Each window starts empty,** without your cookies or accounts. Once you type a password in it, Alfred can no longer see or use it.
- **Some sites must send data just to show results.** Alfred asks before allowing it for that site.

Recognizing payment buttons relies on their English names and on card fields, so check the card before you approve.

## Using Other Apps

Open an app and ask: "Add milk to my Shopping list in Reminders." Alfred reads the app's front window and uses its real buttons, fields and menus, usually while it stays behind your other windows. He needs **Accessibility** permission.

- **Every press asks first.** You can allow one app for one chat, but buttons such as Delete, Send or Install still ask each time. This relies on their English names.
- **Before filling anything in, he shows you every value,** and you can change it.
- **Some apps are off limits,** whatever you ask: Alfred himself, password managers, macOS password and permission prompts, Privacy & Security, terminals, and web browsers. This also covers his older tools for clicking and typing, and common commands that would do the same.
- **Passwords, card numbers and paying are always yours.**

Reading an app gives its contents to your model. Some apps don't describe their windows, and there he can only use screenshots. A terminal inside another app is recognized only if the app names it.

## Searching Your Documents

Choose folders in **Settings → Folders**, then ask: "How much notice does my lease need?" Alfred answers with the file and page. He reads text, PDF, Word, RTF and OpenDocument files, but not scans. Spotlight finds the files, so Alfred keeps no copy of them, and he searches nothing until you add a folder.

## Coding Agents

Ask Alfred to have Claude Code (`claude`) or Antigravity (`agy`) change a project. Each job works in a separate copy of a git project, starting from your last commit. In **Jobs**, you can follow its steps, then review the real changes and use them, send them back or discard them. Alfred never commits or pushes. When an agent needs permission or has a question, the job waits for your answer there.

Save a test command in **Settings → Coding**, and Alfred runs it on the result. The copy is not a sandbox: an agent can still reach other files on your Mac.

## Mail and Calendar

Choose what Alfred uses in **Settings → Mail & Calendar**: Apple Mail, Apple Calendar, or an MCP server that handles them. Apple's apps cover every account added to the Mac. If your choice isn't available, Alfred says so and never uses another. He shows you each message before it is sent, and you can change it first.

## Adding Skills

A skill is a folder with a `SKILL.md` file: a name, a description of when to use it, and instructions. It uses the open [Agent Skills format](https://agentskills.io/specification), so skills can be shared with other agents.

```markdown
---
name: wind-down
description: End the working day. Use when the user says they are done for the day.
---

1. Set the volume to 10.
2. Save a note called "Day done" with one line about today.
```

Add it with **Settings → Skills → Add folder…**, look at it, and turn it on. Alfred uses it when it fits, or when you type `/wind-down`. Skills never skip an approval, and one that changes is turned off until you look at it again.

## Running Tests

```bash
cd sidecar && uv run pytest -v
cd apps/desktop/src-tauri && cargo test --offline
cd apps/desktop && pnpm test --run && pnpm build
```

## License

Alfred is available under the [MIT License](LICENSE). Its dependencies and the models it downloads have their own licenses.
