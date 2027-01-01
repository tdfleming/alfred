# Settings and Approval Rules

Date: 2026-12-31
Status: Draft for review
Roadmap: Phase A in `docs/project-plan.md`

## Intent

Let the user change common preferences without editing YAML, and approve repeated actions once instead of every time, without weakening Alfred's hard safety limits.

"Approvals" is the user-facing name for these rules. "Permissions" already means macOS privacy permissions in the HUD and in `/api/permissions/request`.

**Not included:** configurable hotkeys, unattended routines, command sandboxing, undo, and the mail and calendar tools themselves.

---

## Part 1: Settings

### Storage

- User changes go in `~/.alfred/settings.json`, which holds **only the values that differ from the defaults**.
- Order, lowest to highest: code defaults, `config/settings.yaml`, `settings.json`, `ALFRED_*` environment variables.
- Writes are atomic with `0600` permissions, as `mcp.json` is today.
- An invalid value is ignored, logged and shown in the modal. A file that cannot be parsed is kept as `settings.json.invalid`, and Alfred starts with defaults.
- `voice.json` values are copied over on first start, then the file is renamed `voice.json.migrated`.
- No secrets are stored here.
- `settings.json` and `alfred.db` join the denied paths, so file tools cannot edit settings or rules.

### API

| Route | Behavior |
|---|---|
| `GET /api/settings` | For each setting: value, default, source (`default`, `user`, `environment`) and when a change applies |
| `PATCH /api/settings` | Partial update. `null` resets a value. If any value is invalid, nothing is saved and the response is `422` |

- A `settings_updated` WebSocket event keeps windows in sync.
- The server's CORS setup allows only `GET`, `POST`, `DELETE` and `OPTIONS`, so `PATCH` must be added.
- `/api/voice/config` and `/api/config/effort` stay, but save through the new store. This also fixes effort being lost on restart.
- **The model gets no tool for changing settings.**

### When changes apply

Several values are copied at startup, so saving alone would not change them.

| Setting | Applies | Work needed |
|---|---|---|
| Persona, effort, follow-up time, coding settings | Next use | None or minor; read when used |
| Voice and speed | Immediately | Exists |
| Confirmation timeout | Next confirmation | Update `ConfirmationManager` |
| Model URL and name | Next turn | `SplashClient` must rebuild its HTTP client, after any active turn |
| Wake word and aliases | Immediately | Rebuild the wake matcher |
| Speech recognition model | After restart | Show "Restart needed" |

### Modal

A gear button in `HudHeader` opens it. Escape closes the modal before collapsing the HUD, like the existing modals.

| Section | Contents |
|---|---|
| General | Persona, confirmation timeout |
| Model | Splash URL, model name, default effort, **Test connection** |
| Voice | Voice, speed, preview, wake word, aliases, follow-up time |
| Approvals | Saved rules, and the built-in limits as a read-only list |
| Integrations | Mail and calendar provider; link to the MCP screen |
| Coding | Default agent, projects folder, timeouts, program locations |
| Privacy | What can leave this Mac: search, MCP servers, coding agents |

- Changes save per section with **Save** and **Cancel**. Overridden values have **Reset**.
- The URL field accepts only addresses on this Mac, in line with the strictly local rule.
- Values set by an environment variable are shown but locked.
- Users can add denied paths and blocked commands, but cannot remove built-in ones.

### Mail and calendar provider

The setting is `integrations.mail_provider`: `apple_mail` (default) or `mcp:<server>`, for example `mcp:hyperbox`.

- **Apple Mail:** Alfred registers its own mail tools, built on Mail's AppleScript support. Mail can search, read, draft, reply, send and move messages this way. macOS will ask for Automation access.
- **MCP server:** the Apple Mail tools are not registered. The server's own tools are used, and the system prompt names it as the mail provider. There is no translation layer.
- If the chosen server is missing or disconnected, Alfred says so. It does not switch to Apple Mail silently, which could use the wrong account.
- Calendar works the same way through `integrations.calendar_provider`, defaulting to Apple Calendar through EventKit.

The settings arrive with the tools in Phase C. They are described here so the store and modal have room for them. AppleScript searches can be slow on large mailboxes, so test that before committing to it.

---

## Part 2: Approval rules

### User experience

The confirmation card in the HUD offers:

- **Deny**
- **Allow once**
- **Allow for this chat**, when the action supports it
- **Always allow…**, when the action supports it. It shows the exact scope before saving, for example: *Always let Alfred write files in `~/Documents/Reports`*.

The Orb popover is only 320×160, so it keeps **Deny** and **Allow once** and adds **More…**, which opens the HUD card. A spoken "yes" always means once.

### How a call is decided

The first match wins:

1. Tool is `BLOCKED`, or its safety check fails: **refuse**
2. A deny rule matches: **refuse**
3. The action always needs approval: **ask**
4. The private data check applies: **ask**
5. An ask rule matches: **ask**
6. An allow rule matches: **run**
7. Otherwise, use the tool's normal tier

Saved rules can therefore never override a hard block. If evaluating a rule fails, Alfred asks.

### What can be saved

Tools define their own scopes in code. There are no free-form patterns, because those are easy to make too broad.

| Action | For this chat | Always | Scope |
|---|---|---|---|
| `write_note` | Yes | Yes | Notes folder |
| `write_file` | Yes | Yes | One folder and its subfolders, after resolving symlinks |
| `run_shell` | Yes | Yes | **Exact** command and working folder |
| `close_app` | Yes | Yes | One app |
| `ask_coding_agent`, `run_coding_task` | Yes | Yes | One agent in one project, separately for each tool |
| MCP tools that change something | Yes | Yes | One tool on one server |
| Sending messages, `delete_file`, destructive MCP tools | No | No | Always asks |
| Mouse, keyboard, `visual_click`, `rex_send_input`, `rex_open_tab` with a command | No | No | Always asks |

- **Shell rules match exactly.** A prefix rule for `git status` would also match `git status; rm -rf …`.
- **Mouse and keyboard stay one at a time,** because a screen position does not say what is being clicked. Revisit with element control in Phase C.
- **MCP rules are tied to the tool's definition and its server's command.** If either changes, the rule stops applying and Alfred asks again.
- **Folder rules need a visible folder inside the home folder.** The home folder itself, `~/Library` and anything hidden (such as `.git` or `.zshrc`) always ask, because files there can change settings or run code.
- **Some shell commands can't be saved:** those containing a secret, several lines, or more than 300 characters.
- **More MCP tools always ask:** tools named for sharing, posting, paying, or running whatever they are given, such as `tool_call`. One approval of the last kind would cover everything.
- **If the target changes while a card is open,** such as the active project, the call is refused.

### Coding agents

`ask_coding_agent` changes from running freely to asking. The first use in each project explains that project content may be sent to the agent's cloud service. **Always allow** then covers that agent in that project.

### Private data check

Alfred may read a message or page containing hidden instructions. The risk is highest when a chat contains **both** untrusted content and private data, and a tool can send information out.

Each chat keeps two labels, set by tool results:

| Source | Untrusted | Private |
|---|---|---|
| Web pages and search results | Yes | No |
| Mail and most MCP results | Yes | Yes |
| Files, screenshots, terminal output | Yes | Yes |
| Notes | No | Yes |

- When both are set, outbound tools ask first: `open_url`, `web_search` and MCP servers marked as public web.
- A URL the user typed in the current message does not ask.
- **Allow for this chat** is available, so research that mixes files and web pages stays usable. The card explains the risk, because choosing it turns the check off for that tool.
- Labels are stored with the chat, because earlier tool results are replayed in later turns. A new chat starts clear.
- The Orb popover offers only Deny and **More…** for this check, because it is too small to show a whole link.
- Chats from before this check are given both labels if they used any tool.
- MCP servers get a **Uses the public web** switch for services such as Firecrawl, which is on by default for well-known ones. Their results count as untrusted but not private, so plain web research does not prompt.

**Remaining risk:** saved memories are in every prompt and do not set the private label. A hostile web page could still try to extract them. Counting them would make almost every web request ask. Searchable memory in Phase B will reduce how much is exposed.

### MCP "safe" mode

It currently allows everything, including tools marked destructive. Change it so destructive tools still ask, and label it **Trusted**. This affects servers already set to `safe`.

### Recursive delete commands

This replaces the earlier "Ask-Before-Block" request. Before this change, any `rm -rf` on a path starting with `/`, `~` or `$HOME` was blocked.

- **Still blocked:** `/`, the home folder itself, everything in it (`~/*`), system folders and denied paths.
- **Now asks,** as destructive with no save option: one simple command on another folder, such as `rm -rf ~/Downloads`.
- **Still blocked:** anything Alfred cannot parse with certainty, including chained commands, wildcards, substitutions and other variables.
- **Judged by target, not spelling.** Spellings the old patterns missed, such as `rm -rf -- ~`, are now blocked, as is a folder that can contain protected files, such as `~/Library`. Symlinks are followed.
- **Outside the home folder,** only folders inside a temporary folder or on another disk can be approved.
- **Text sent to a Rex terminal keeps the old block,** because the terminal may be connected to another computer.
- **Chained deletes of relative paths,** such as `npm run build && rm -rf dist`, still ask as before. No command that deletes files can be saved.

`shutdown` and `reboot` need no change. They are not blocked today and already ask, like every shell command. `sudo` stays blocked.

### Storage and API

SQLite table `permission_rules`: `id`, `effect` (`allow`, `ask`, `deny`), `tool_name`, `scope_type`, `scope_value`, `label`, `tool_hash`, `created_at`, `last_used_at`, `use_count`. Expiry is added with routines in Phase D. Chat rules stay in memory, tied to the session, and end when Alfred restarts. `sessions` gains a `data_labels` column.

| Route | Behavior |
|---|---|
| `GET /api/approvals` | List saved rules |
| `POST /api/approvals` | Add a deny or ask rule from the settings modal |
| `DELETE /api/approvals/{id}` | Remove a rule |
| `POST /api/confirm` | Adds an optional `option_id`; without it, approval means once |

- The server creates the options and stores them with the pending request. The client returns only an ID, so it cannot widen the scope.
- A rule is saved only if that response is the one that settles the request.
- Audit entries record `approved:rule:<id>` for calls allowed by a rule.
- **The model gets no tool for viewing or changing rules.**

### Code changes

- `Tool` gains an optional function that returns its available scopes, plus flags for *always ask*, *outbound* and *data labels*.
- `ToolRegistry.execute` gains a context with the session ID and the user's current message.
- New `sidecar/alfred/tools/approvals.py` makes the decision, keeping `registry.py` small.
- `ConfirmationManager` carries the chosen option with its decision, keeping its first-response-wins behavior.
- `visual_click` keeps its own confirmation for each step.

### Related fix: MCP environment

MCP servers inherit all of Alfred's environment variables. Pass only basics (`PATH`, `HOME`, `USER`, `SHELL`, `LANG`, `TMPDIR`) plus the server's configured values. A server that relied on an inherited variable will need it added in the MCP screen, so mention this in the release notes.

---

## Tests

- **Settings:** precedence, reset, invalid values and files, voice migration, all-or-nothing `PATCH`, non-local URL rejected, model change during an active turn.
- **Rules:** decision order, symlink and `..` escapes, exact shell matching, changed MCP definitions, chat rules not crossing sessions.
- **Confirmation:** unknown option IDs rejected, two simultaneous responses, voice approves once only.
- **Private data check:** hostile email then `open_url` asks; web-only research does not; labels survive a restart.
- **Delete commands:** each example above, plus quoting, chaining and symlinks.
- **UI:** modal sections, reset, Escape order, card options, Orb **More…**.

## Build order

Each step can be its own pull request:

1. Settings store, API and voice migration
2. Settings modal
3. Decision logic, saved rules and API
4. Confirmation card options and the Approvals section
5. Private data check, coding agent prompt, MCP mode and environment changes
6. Recursive delete change

## Done when

- Common settings can be changed in the HUD and survive a restart.
- Writing a second file to an approved folder does not ask; writing outside it does.
- The hostile email test cannot open a URL without approval.
- No saved rule can bypass a built-in block.
