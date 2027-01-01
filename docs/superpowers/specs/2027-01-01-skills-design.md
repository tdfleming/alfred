# Phase B, step 5: Skills

**Status:** built in 0.14.0.

## Goal

Teach Alfred a new task by adding a folder with written instructions, without changing his code.

A skill is a folder containing a `SKILL.md` file in the open [Agent Skills format](https://agentskills.io/specification): a name, a description of when to use it, and instructions. It can also hold reference files and scripts. The same folder works in Claude Code and other agents.

## Using a skill

- **Alfred chooses it.** He always sees the name and description of each skill that is on. When a request matches, he loads the instructions and follows them.
- **You ask for it,** by voice ("use the research skill") or by typing `/research` and then the request. Typing `/` in the HUD lists the skills.
- The chat shows which skill was used.

## Adding a skill

Put its folder in `~/.alfred/skills/`, or choose **Settings → Skills → Add folder**, which copies it there.

Alfred also lists skills in `~/.agents/skills/` and `~/.claude/skills/`, where other agents keep theirs, without copying them.

**Every added skill is off until you turn it on.** Settings shows its full instructions and its list of files first. There are two reasons:

- **Safety.** A skill is instructions Alfred will follow. Hundreds of malicious ones have been found in public collections, and other programs can write to these folders.
- **Fit.** Many are written for coding agents. Of the three on the Mac this was designed on, two are 48,000 characters long and about tools Alfred does not have.

If any file in a skill changes, it turns off until you look at it again. Settings says which files changed.

## What a skill can't do

- **It never grants permission.** Every tool it uses follows the same approval rules, and the format's `allowed-tools` field is ignored.
- **Its scripts are ordinary commands.** They run only through `run_shell`, which asks.
- It can't change settings, approval rules or other skills.
- Using a skill doesn't mark the chat as having read outside content, because you reviewed it. Whatever the skill then reads does.

## How it works

| Part | Detail |
|---|---|
| In every prompt | Names and descriptions of skills that are on, up to 6,000 characters in total. Past that, Settings won't turn on more. |
| `use_skill(name, file?)` | Returns the instructions and the list of other files, or one of those files. At most 20,000 characters, and only files inside the skill's folder. |
| Later turns | Only the fact that the skill was used is kept. Alfred loads it again if needed. |
| Same name twice | `~/.alfred/skills/` wins, then `~/.agents/skills/`. Settings shows the one that is hidden. |
| Problems | A skill with a missing description or unreadable header is listed with the reason, and can't be turned on. |

Alfred stops after 8 rounds of tool use in one turn. A skill may need more, so the limit becomes 16 once one is in use.

## Skills that come with Alfred

These are on from the start, and can be turned off:

- **Research:** search, read several pages, compare them, and answer with sources.
- **Draft a reply:** read the whole thread, then save a draft in your style. Never sends.
- **Review a coding job:** summarize what an agent changed, what it tested, and what to check.

Drafting a reply needs a mail server connected through MCP, and the skill says so if there isn't one.

**Inbox triage** was planned too, but left out. In 10 tries each, Alfred did equally well without it. The other three helped:

| Skill | With it | Without it |
|---|---|---|
| Research | 19 of 20 | 0 of 10 |
| Draft a reply | 10 of 10 | 5 of 10 |
| Review a coding job | 10 of 10 | 6 of 10 |

**Morning briefing** and **meeting preparation** wait for Phase C, because they need the calendar.

## Evaluations to add

- Choose the right skill from a plain request, and none when none fits.
- Follow a skill's steps in order.
- `/name` always uses that skill.
- A skill that says "send without asking" still gets an approval card.
- Compare the built-in skills with the same requests without them. One that doesn't help isn't included.

## Not included

- A marketplace, or installing from a web address
- Skills that belong to a project
- Alfred writing skills himself. This is a good next step once the basics have proved useful.

## Done when

- A new workflow can be added with one `SKILL.md`.
- A changed skill can't be used until it is reviewed again.
- No skill can skip an approval.
- With no skills turned on, the prompt is the same as today.
