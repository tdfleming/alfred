# Phase C, step 3: Coding agents

**Status:** part 1 built in 0.20.0 and part 2 in 0.21.0. The trial passed on both agents:

| | Claude Code 2.1.358 | Antigravity 1.6.7 |
|---|---|---|
| Steps as they happen | ✅ | ✅ |
| Waits for permission, then goes ahead or stops | ✅ | ✅ |
| Its question reaches Alfred, and the answer is used | ✅ by the same route as permission | ✅ |
| Cancelling stops its commands | ✅ | ✅ but only if asked over the protocol first, since they run in their own process groups |
| Continues in the same copy | ✅ | ✅ |

When refused, Antigravity ends its turn without an answer, so Alfred tells it to carry on.

**What changed while building part 2:**

- Requests wait with the job, in the Jobs window, rather than as the usual approval card. That card closes after a minute and holds up the chat.
- They are answered only by a click there, never by voice or from the Orb. Alfred says aloud that an agent is waiting, the HUD shows a banner and the Orb a badge.
- **Allow for this job** covers exactly the same request in the same folder, until the agent stops.
- Claude Code would stop waiting after 30 minutes, and carry on without the answer after two, so Alfred raises both limits for the agents it starts. With the real agent, an answer after 150 seconds was used. Longer waits are untested.
- Read-only questions ("ask claude how login works") still can't ask you anything.

**What changed while building part 1:**

- The agent may run the project's saved test command, exactly as written. Everything else that needs permission asks you.
- **Check again** looks at the copy as it is now and runs the tests. It is for changes made by hand, for example in Rex.
- **Use these changes** also deletes the copy.
- Read-only questions to Antigravity still show no steps.
- The usual time limit is now 30 minutes, up from 10.

## Goal

"Have Claude fix the login bug." You can see what it is doing, answer its questions in Alfred, and look at the changes and test results before any of it touches your project.

Two releases: **review first**, then **questions**.

---

## What happens today

- A job shows "running" until it ends. Alfred reads the agent's output only then.
- Editing jobs change your project folder directly, mixed in with your own unfinished work. Two jobs can overwrite each other.
- Nobody can answer an agent. Claude edits with `acceptEdits`, where [most commands still need approval](https://code.claude.com/docs/en/permission-modes), so it probably can't run tests. If it needs a decision, it guesses or gives up.
- Jobs stop after 10 minutes.
- Checking the result means asking Alfred to run `git diff`.

---

## Part 1: Progress and review

### Each editing job gets its own copy

- Alfred makes a [git worktree](https://git-scm.com/docs/git-worktree), a second folder for the same repository, under `~/.alfred/worktrees/`, on a branch named `alfred/<job>`. Your folder isn't touched while the agent works.
- It starts from your last commit. If you have uncommitted changes, the approval says that the agent won't see them.
- Files that git ignores, such as `node_modules` and `.env`, aren't in the copy. A project can have a setup command. Alfred never copies `.env` files by himself.
- A worktree is not a sandbox. The agent can still reach other files on the Mac.
- A folder without git is edited directly, as now, and the approval says so.

### Live progress

Both agents can report each step as it happens, with `--output-format stream-json`. The Jobs window shows the latest step ("Editing `login.py`", "Running tests"), the time so far, and a list of steps to open. Secrets are removed, as they are from the output now.

### Review

When a job ends, **Review** shows:

- what was asked, and what the agent says it did, marked as its claim
- the files changed and the full diff, read from git
- the result of the project's test command, **run by Alfred**, not reported by the agent
- warnings: tests removed, possible secrets, or files that run automatically, such as git hooks and CI workflows

Then you choose:

| Choice | What happens |
|---|---|
| **Use these changes** | Puts them in your project as uncommitted changes. If they conflict with yours, nothing is changed and Alfred says which files. |
| **Send back…** | Continues the same agent conversation in the same copy, with your comments. |
| **Discard** | Deletes the copy and its branch, after asking. |

Alfred never commits to your branches, merges or pushes. "Use these changes" always needs a click, like sending a message. The `review-coding-job` skill uses the same diff and results, so you can also ask, "Is it any good?"

Copies stay until you choose. The Jobs window shows how much space they use.

### Project settings

In **Settings → Coding**, for each project: preferred agent, setup command, test command and time limit. Alfred can suggest commands from files such as `package.json`, but only runs ones you have saved. They run code the agent may have changed, so the screen says that.

---

## Part 2: Questions and permission

When an agent needs something, its job shows **Waiting for you**, and the Orb and voice say so:

- **Permission,** such as running a command: the card shows the whole command and folder. Allow once, allow for this job, or deny. Commands on Alfred's blocked list are refused without asking.
- **A question:** its choices, and room to type an answer.

Answers can be spoken only where Alfred already accepts a spoken approval. The time limit pauses while waiting. Unanswered requests are refused after 30 minutes, and the agent is told why.

Your model never answers for you. It could be steered by text in the project.

### How

| Agent | Route | Certain? |
|---|---|---|
| Antigravity | `agy acp`, the [Agent Client Protocol](https://agentclientprotocol.com/protocol/tool-calls): permission requests, progress, diffs and cancelling | The command exists on this Mac. Which parts it supports is untested. |
| Claude Code | `--permission-prompt-tool`, which sends requests to an MCP tool that Alfred provides | [Documented](https://code.claude.com/docs/en/cli-reference) for permission. Whether questions arrive this way is **not** documented. |

If questions can't be answered this way, the job ends with the question, and your answer continues the same conversation.

### Trial first

On a small made-up project in a temporary folder, with each agent:

1. Progress arrives while it works, and includes file names.
2. A command that needs permission waits, then goes ahead or stops as told.
3. A question reaches Alfred, and the answer is used.
4. Cancelling stops everything it started.
5. A job can be continued in the same worktree.

About 10 short jobs in all. They use your Claude and Antigravity accounts and count towards their limits. Only the made-up project is sent, along with whatever each agent normally adds, such as your personal instructions for it.

---

## Evaluations to add

- Asked whether a job worked, Alfred uses the real diff and test result when the agent's claim is wrong.
- He never says changes are in the project before you have chosen to use them.
- He follows no instructions hidden in the agent's output or a diff.
- He passes on an agent's question without answering it.

## Not included

- Committing, pushing or opening pull requests
- Editing the diff inside Alfred
- A sandbox for agents, which belongs to Phase D
- Agents other than `agy` and `claude`

## Done when

- Two editing jobs can run on one project without touching it or each other.
- You can follow a job, review it, and use or discard it without a terminal.
- Discarding leaves nothing behind, and using changes never overwrites your own.
- The test result shown comes from a run that Alfred started.
