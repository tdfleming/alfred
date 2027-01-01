# Alfred: Capability Analysis and Roadmap Proposal

**Date:** 2026-12-31
**Status:** Phase order approved 2026-12-31 and added to [`project-plan.md`](project-plan.md).

## 1. Summary

Alfred is already strong in voice, desktop presence, per-action safety and auditing. Compared with other agents, it is missing the layer that lets a user **teach it, configure it and trust it with unattended work**.

The five most valuable additions, in build order:

1. **Settings store and settings modal.** Most later features need somewhere to keep and show their configuration.
2. **Saved permission rules.** Every `CONFIRM` call asks again today, so unattended work is impossible.
3. **Skills,** using the open Agent Skills format.
4. **Readable web and local knowledge search.** Alfred's built-in tools open a web search but cannot read the results. An MCP server such as Firecrawl fills this gap today, but needs separate setup.
5. **Routines:** scheduled work that runs inside explicit limits, with sandboxing and undo.

### Decisions this is based on

| Question | Answer |
|---|---|
| Audience | Tony first, then open source |
| Cloud models | Any OpenAI-compatible server the user chooses, local by default (changed 2026-12-31; first decided as strictly local) |
| Autonomy | Act unattended within set limits |
| Main jobs | Mac control, directing coding agents, email and calendar, research and knowledge, with room to expand |

"Room to expand" is why skills, MCP and permission rules rank above any single integration: they let new areas arrive without changes to the core.

## 2. How Alfred compares

Compared: **OpenClaw** and **Hermes Agent** (always-on personal agents), **Claude Code** and **Codex** (coding agents), **goose** (open-source, extensible agent) and **Raycast** (Mac assistant).

"Not checked" means the pages read did not settle it. It does not mean the feature is missing.

| Capability | Alfred today | Elsewhere | Gap |
|---|---|---|---|
| Voice, wake word, barge-in | Local, with echo cancellation | Hermes lists a voice mode; the rest not checked | **Strength** |
| Confirmation and audit | Every risky call; click or voice; redacted log | Common, but voice approval was not seen elsewhere | **Strength** |
| Emergency stop | OS-wide hotkey, also ends coding jobs | Not checked | **Strength** |
| Skills | None (Python plugins only) | OpenClaw, Hermes, goose, Codex, Claude Code, Raycast | **Large** |
| Settings UI | Voice and MCP saved; effort can be changed but is not saved | goose, Hermes and Raycast have settings screens | **Large** |
| Saved permission rules | None | Claude Code, goose, Hermes, OpenClaw | **Large** |
| Scheduled work | None | OpenClaw, Hermes, Codex, Raycast | **Large** |
| Sandboxed commands | None; text patterns only | Claude Code (opt-in), Codex, OpenClaw (opt-in), Hermes (backends) | **Large** |
| Undo | None | Claude Code; Hermes (opt-in) | **Medium** |
| Reading the web | Built-in tools open a browser tab only; possible with an MCP server such as Firecrawl | Claude Code fetches pages; others not checked | **Medium** |
| Memory | Flat list, all added to every prompt | Hermes: small curated files plus full-text search. OpenClaw: Markdown plus search tools | **Medium** |
| Long conversations | Last 30 messages, then dropped | goose compacts at 80% of the window; Claude Code and OpenClaw also compact | **Medium** |
| Mac control | Screenshot, then click a coordinate | Peekaboo returns a map of UI elements and can act on background apps | **Large** |
| Coding agent output | Shown when the job ends | `claude` and `agy` can both stream JSON | **Medium** |
| MCP | stdio, 2024-11-05 protocol, tools only | Current specification is 2026-07-28 | **Medium, growing** |
| Hooks | None | Claude Code, OpenClaw | **Small for now** |
| Subagents | None (coding jobs only) | Claude Code, Codex, OpenClaw, Hermes | **Small for now** |
| Tool search | None | Claude Code, OpenClaw, Hermes, goose | **Small; see 3.1** |

## 3. Findings that change priorities

### 3.1 Tool count is not a problem yet

Other agents hide most tool definitions until needed. I tested whether Alfred needs this, using the local `Qwen4-35B-A3B`, the real 36 built-in tools and made-up MCP tools:

| Tools | Prompt tokens | First reply token, first run | First reply token, cached (median) | Correct tool chosen |
|---|---|---|---|---|
| 36 | 3,867 | 0.84s | 0.05s | 12/12 |
| 96 | 12,685 | 2.67s | 0.04s | 12/12 |
| 196 | 27,406 | 4.97s | 0.05s | 12/12 |

Splash reports a 786,432-token context window, so schemas are a small share of it.

**Limits of this test:** 12 easy, single-step requests, one run each. It says nothing about ambiguous requests or long tool chains. Other users' smaller models may do worse, and published studies do find accuracy falling as tools are added.

**Conclusion:** defer tool search. Revisit it when the evaluation suite shows errors, or for smaller models at open-source release.

### 3.2 The 30-message cutoff looks unnecessarily tight

`Agent.run_turn` loads only the last 30 messages (`sidecar/alfred/brain/agent.py`). With this context window, a token budget would keep far more. Start there, and add summarizing only when the budget fills. Once a chat passes 30 messages, the sliding window also changes the start of the history each turn, which probably defeats prompt caching. I have not measured that.

### 3.3 Safety gaps to close before unattended work

These matter more once nobody is watching:

- **A path for leaking data.** Alfred reads untrusted text (email through MCP, screenshots, files), and `open_url` and `web_search` run without confirmation. A malicious email could try to make Alfred open a URL containing private data.
- **MCP servers inherit Alfred's full environment.** `StdioMCPClient.connect` copies `os.environ`. The auth token is already removed, but other secrets there are passed on.
- **MCP "safe" mode allows everything,** including tools the server itself marks as destructive.
- **Shell protection is text matching.** Patterns can be worked around, and an approved command can read credential files (already noted in the project plan).
- **`ask_coding_agent` runs without confirmation** and can pass project content to a cloud-backed CLI. That may be fine, but under a strictly local rule it should be a visible choice.

### 3.4 MCP support is ageing

Alfred opens with `initialize` and version `2024-11-05`. The 2026-07-28 specification removes that handshake. Servers supporting both eras still work; **servers supporting only the new version will fail**. On stdio, the specification's advice is to try `server/discover` first and fall back to `initialize`. Remote servers over HTTP also need OAuth support.

### 3.5 The "Ask-Before-Block" request needs rewording

The request at the end of `project-plan.md` does not match the code:

- There is no `safety.json`. Patterns live in `config/settings.yaml`.
- `shutdown`, `reboot` and `halt` are not blocked. As shell commands they already ask for confirmation.
- `rm -rf ~/Downloads` **is** blocked, because the pattern matches any `rm -rf` on a path starting with `/`, `~` or `$HOME`.

The underlying idea is sound. I folded it into permission rules (4.2).

## 4. Proposed features

Size is relative: **S** is contained, **M** spans a few modules, **L** spans several layers or needs a design spec.

### 4.1 Settings store and modal (M)

- One validated user file, `~/.alfred/settings.json`, layered over the defaults in `settings.yaml`. Move `voice.json` into it.
- `GET` and `PATCH /api/settings`. The response marks which changes need a restart.
- Modal sections: **General** (persona, start at login), **Model** (URL, model, effort, connection test), **Voice** (voice, speed, wake word, follow-up time), **Permissions**, **Skills**, **Integrations** (existing MCP screen), **Coding** (default agent, folders, timeouts), **Privacy and data** (what can leave the Mac, export, delete), **Diagnostics**.
- Each setting shows whether it is a default or an override, with a reset.
- Credential paths and other hard blocks are visible but cannot be turned off here. The model gets no tool for changing settings that affect safety.

### 4.2 Permission rules (L)

- Three outcomes: `deny`, then `ask`, then `allow`. Deny always wins, as in Claude Code.
- Confirmation cards gain **Allow once**, **Allow for this chat** and **Always allow…**, which shows exactly what the rule will cover.
- Rules match a tool and its arguments: a folder, a command prefix, an email recipient, a project.
- Rules can belong to one routine, expire and carry limits, such as "at most 10 archives per run".
- Some actions never get an "always" option: sending to a new recipient, permanent deletion, credential access.
- Destructive MCP tools still ask in "safe" mode.
- After Alfred reads untrusted content in a turn, actions that send data out ask again, even if normally allowed.
- With nobody present, `ask` means **queue it for review**, not approve it.

### 4.3 Skills (M)

Use the open [Agent Skills format](https://agentskills.io/specification.md): a folder with a `SKILL.md` file. The same skill can then work in Claude Code, Codex, goose and Raycast.

- Read `~/.alfred/skills/` and `~/.agents/skills/`. Offer `~/.claude/skills/` as an opt-in.
- Load only names and descriptions at first, then the full text through an `activate_skill` tool. Also support `/skill-name` and voice.
- **Skills never grant permission.** Treat the format's experimental `allowed-tools` field as a request the user reviews.
- Skill scripts go through the same permission checks and sandbox as any command.
- Project skills load only after the user trusts that project.
- Install from a local folder or a pinned Git commit, after showing the contents. **No marketplace.** Researchers found hundreds of malicious skills on OpenClaw's ClawHub.
- Starter skills: inbox triage, draft a reply, morning briefing, review a coding job, research a topic, meeting preparation.
- Later: Alfred drafts a skill from a finished task, saved only after approval. Hermes offers a similar approval setting.

### 4.4 Research and knowledge

| Feature | Size | Notes |
|---|---|---|
| `fetch_page` | S | Returns readable text. Blocks local and private addresses. Marks content as untrusted. |
| Search that returns results | S–M | User picks the provider, for example a self-hosted SearXNG. Queries leave the Mac, so show that in Privacy. |
| Full-text search of chats, notes and memories | M | SQLite FTS5; already in the earlier plan. |
| Better memory | M | Small always-loaded profile, the rest searched. Add source, date and editing. |
| Folder search | M | User-chosen folders with citations. Full-text first; local embeddings only if that falls short. |
| Document reading | S–M | PDFs and images. Splash reports support for both as input. |

### 4.5 Mac control

| Feature | Size | Notes |
|---|---|---|
| Accessibility element control | L | Find buttons and fields by role and name, act, then check the result. Keep screenshots as fallback. |
| Shortcuts and AppleScript | M | List and run the user's Shortcuts; scripts always ask. |
| Window and app context | S | Front app, window title, selected text, clipboard on request. |
| Window capture and local OCR | S–M | Already in the earlier plan. |
| Global text actions | M | Select text anywhere, then rewrite, summarize or ask. |

**Try Peekaboo over MCP before building element control.** It is MIT licensed, runs over stdio and needs macOS 15 or later. A trial would show how well the local model uses element maps before any native work.

### 4.6 Email and calendar

- Confirmation cards showing recipient, subject and body, with editing before approval (**M**, already in the earlier plan).
- Calendar support through MCP or macOS EventKit (**M**).
- Draft first by default. Sending always asks unless a narrow rule allows it.
- Follow-up tracking: "tell me if they haven't replied by Friday" (**M**, needs routines).

### 4.7 Directing coding agents

- **Live progress (M).** Both installed CLIs support `--output-format stream-json`; Alfred uses `json`, which reports only at the end.
- **Answer agent questions from Alfred (L).** Pass permission prompts to Alfred's confirmation card. `claude` documents a host-handled option; `agy` offers an Agent Client Protocol server worth investigating.
- **Review step (M).** Show the diff, test result and summary, then accept, send back or discard.
- **Separate worktree per editing job (M),** so parallel jobs do not collide and discarding is clean.
- **Project profiles (S)** and reading a project's `AGENTS.md` or `CLAUDE.md` (**S**).

### 4.8 Unattended work

| Feature | Size | Notes |
|---|---|---|
| Routines | L | Schedule or file/job trigger, plus a prompt or skill, a tool list, rules and limits. |
| Separate runs | M | `Agent` has one turn lock and `cancel()` stops every turn. Routines need their own sessions and must yield to live voice. |
| Run inbox | M | What ran, what changed, what needs approval. |
| Command sandbox | L | Limit file writes and network access. Codex uses macOS Seatbelt. |
| Undo | M | Copy files before changing them; send deletions to the Trash. Shell changes and sent email cannot be undone, and the UI should say so. |
| Pause switch | S | Stop all routines, and include them in the emergency stop. |

Start with read-only routines. Allow changes only after rules, sandboxing and undo are in place.

### 4.9 Reliability and open source

- **Evaluation suite (M).** Scripted tasks against the real model: tool choice, multi-step work, refusing instructions hidden in content, honest failure reports. Current tests cover code; only one test uses the live model.
- **Run details (S–M).** Show tool calls, timing and tokens per reply. Tool records are already stored.
- **MCP update (M),** then remote servers with OAuth (**L**).
- **Restart sidecar (S)** and **first-run checks (M)**, both already planned.
- **Other local servers (M):** Ollama, LM Studio, llama.cpp, MLX. Alfred now adapts to what each server supports; testing against each one remains.
- **Release basics (S–L):** choose a license (the repository has none), contributor and security guides, documented plugin interface, signed builds.

## 5. Proposed phases

| Phase | Contents | Done when |
|---|---|---|
| **A. Foundations** | Settings store and modal; permission rules; safety gaps in 3.3; token-based history; first evaluations; sidecar restart. Split `api.py` and `useAlfred.ts` as these areas are touched | Common settings need no YAML, repeated approvals can be saved, and the leak test fails safely |
| **B. Teach and learn** | Skills; page reading and search; full-text search; better memory; MCP protocol update | A new workflow can be added with one `SKILL.md`, and research answers cite pages Alfred read |
| **C. Daily work** | Email cards and calendar; live coding progress and review; Peekaboo trial, then element control; Shortcuts | Email, coding review and common app tasks work from start to finish by voice or HUD |
| **D. Unattended** | Read-only routines and run inbox; then sandbox and undo; then routines that make changes | A morning briefing runs reliably, and an approved routine cannot exceed its limits |
| **E. Open source** | License, other model servers, first-run setup, documentation, signed builds, tool search if evaluations call for it | Someone else can install and use Alfred without help |

### Changes from the earlier plan

- The settings modal moves from Phase 4 to first.
- Skills become a general system, not only email prompts.
- Permission rules, sandboxing, undo, web reading and evaluations are new.
- Schedules move behind the safety work they depend on.
- The hygiene work in Phase 1 happens alongside features instead of blocking them.

## 6. Not recommended now

- **Skill marketplace:** high security risk, little benefit for one user.
- **General subagents:** one local model limits the benefit, and coding agents already cover the main case. Revisit for long research.
- **Chat channels** (WhatsApp, Telegram and similar): they send conversations through outside services and add ways in for attackers.
- **Always-on screen recording for memory:** a large privacy cost.
- **A model that approves its own actions:** fixed rules are easier to trust. A reviewing model could later add warnings, never approvals.
- **A general hook system:** permission rules and routines cover the known needs first.

## 7. Decisions made

1. **Search queries may leave the Mac** when the user asks for a search, with the provider shown.
2. **`ask_coding_agent` needs approval once per project.**
3. **Apple Mail is the default mail service,** and the user can choose another, such as Hyperbox over MCP. Calendar is assumed to follow the same approach, with Apple Calendar as the default.
4. **The phase order is approved.**

Still open: which license to use. This is not needed until Phase E.

## 8. Sources and confidence

Alfred's behavior was checked in the code, and the timings in 3.1 were measured on this Mac. Descriptions of other agents come from their documentation, not from running them.

- **Skills and MCP:** [Agent Skills specification](https://agentskills.io/specification.md), [client guide](https://agentskills.io/client-implementation/adding-skills-support.md), [MCP changes](https://modelcontextprotocol.io/specification/2026-07-28/changelog), [MCP versioning](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning.md), [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md)
- **OpenClaw:** [approvals](https://docs.openclaw.ai/tools/exec-approvals), [sandboxing](https://docs.openclaw.ai/gateway/sandboxing), [automations](https://docs.openclaw.ai/automation/cron-jobs), [memory](https://docs.openclaw.ai/concepts/memory), [tool search](https://docs.openclaw.ai/tools/tool-search), [hooks](https://docs.openclaw.ai/automation/hooks)
- **Hermes Agent** (its official index links to this domain): [skills](https://hermesagent.com/docs/user-guide/features/skills), [memory](https://hermesagent.com/docs/user-guide/features/memory), [schedules](https://hermesagent.com/docs/user-guide/features/cron), [security](https://hermesagent.com/docs/user-guide/security), [checkpoints](https://hermesagent.com/docs/user-guide/checkpoints-and-rollback), [tool search](https://hermesagent.com/docs/user-guide/features/tool-search)
- **goose:** [skills](https://goose-docs.ai/docs/guides/context-engineering/using-skills.md), [permissions](https://goose-docs.ai/docs/guides/managing-tools/tool-permissions.md), [context management](https://goose-docs.ai/docs/guides/sessions/smart-context-management.md)
- **Claude Code:** [permissions](https://code.claude.com/docs/en/permissions.md), [sandboxing](https://code.claude.com/docs/en/sandboxing.md), [checkpoints](https://code.claude.com/docs/en/checkpointing.md), [hooks](https://code.claude.com/docs/en/hooks.md), [headless mode](https://code.claude.com/docs/en/headless.md), [tool search](https://code.claude.com/docs/en/agent-sdk/tool-search.md)
- **Codex:** [approvals and sandbox](https://learn.chatgpt.com/docs/agent-approvals-security.md), [scheduled tasks](https://learn.chatgpt.com/docs/automations.md)
- **Raycast:** [September 2026 release](https://raycast.com/changelog/macos/2-3), [May 2026 release](https://www.raycast.com/changelog/macos/0-56)
- **Mac control:** [Peekaboo](https://github.com/openclaw/Peekaboo)
- **Skill security:** [Unit 42](https://unit42.paloaltonetworks.com/openclaw-ai-supply-chain-risk/), [Snyk](https://snyk.io/articles/clawdhub-malicious-campaign-ai-agent-skills/) (read as search summaries, not in full)
- **Tool count studies:** [arXiv 2510.00229](https://arxiv.org/html/2510.00229v3), [ToolDreamer](https://arxiv.org/pdf/2510.19791) (read as search summaries, not in full)
