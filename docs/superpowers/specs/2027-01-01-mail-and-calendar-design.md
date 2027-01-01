# Phase C, steps 1 and 2: Mail and Calendar

**Status:** part 1 built in 0.18.0. Parts 2 and 3 built together in 0.19.0, because the choice of service needs both sides. Apple Mail and Apple Calendar have **not been tried with real accounts yet**; see the [checklist](../../testing-checklist.md).

**What changed while building parts 2 and 3:**

- **Settings → Mail & Calendar** has one choice for mail and one for calendar: **Choose for me**, the Apple app, any MCP server, or **None**. "Choose for me" uses a connected server that handles it, then stays with that one even if it disconnects. Without one, it uses Apple's app. Tools of the services not chosen are hidden.
- The speed trial is a button, **Check Apple Mail**, which reports how long listing mail took. Nothing is limited automatically if it is slow.
- New events go to the calendar macOS uses by default, unless one is named. There is no separate setting.
- Adding events can be allowed always, for the usual calendar or a named one. Changing one always asks.
- Alfred is told what a new or moved event overlaps, after it is saved.
- Replies from Apple Mail stay in the same conversation but don't quote the earlier message.
- "Reply to Dana" now opens the message card to send. "Draft a reply" still only saves a draft.

## Goal

"What's on today, and does anything need a reply?" Alfred reads your calendar and mail, drafts replies, and sends only what you have read and approved.

Three parts, each released separately:

1. **See exactly what will be sent.** Works with Hyperbox and any other mail server now.
2. **Calendar,** with Apple Calendar.
3. **Apple Mail,** for anyone without a mail server.

Apple Mail was to come first. It moves last because Tony uses Hyperbox, and because its speed has to be tested before building on it.

---

## Part 1: See exactly what will be sent

### What happens today

Approving an email means approving something you can't properly read:

- The Orb and the spoken prompt show or read about 36 characters of each field, and can approve from that.
- The full card shows at most four fields, run together with no line breaks.
- Detected secrets are hidden on the card but still sent.
- It expires after 60 seconds by default.
- **Saying "allow" can approve a request that the Orb holds back for review** because it may send private data.

### The new card

For any tool that sends a message:

- **To, Cc, Bcc, subject and the whole text,** laid out like an email, with attachments listed by name. Any other field is listed below, so nothing is hidden.
- **Exactly what will be sent.** A detected secret is shown and marked with a warning.
- **You can edit it** before choosing **Send**. Alfred is told what was really sent.
- **New recipients stand out:** an address Alfred has not sent to before is marked. (This was to compare with the email being answered, but a hostile email could simply include the address.)
- It waits 10 minutes, then closes without sending.

If a tool sends a saved draft by its number, the card can't show the text. It says so, and asks you to check the draft first.

### Orb and voice

- The Orb offers **Deny** and **Review…**.
- By voice, Alfred says who it is for and the subject, then asks you to check the screen. You can say "deny", but **not approve by voice**. The same applies to everything else held back for review, which closes the gap above.

### How

- Fields are recognized by their usual names, such as `to`, `subject` and `body`. Everything else is shown as it is.
- An edited message goes through the same safety checks again. Only the text fields and recipients can be edited.
- Sending still can't be saved as "always allow".

---

## Part 2: Calendar

Built on EventKit, Apple's calendar framework. It covers every account added to the Mac, including iCloud, Google and Exchange, without opening the Calendar app.

| Tool | Approval |
|---|---|
| `list_events(from, to, find?)` | None |
| `find_free_time(from, to, minutes)` | None |
| `create_event`, `update_event` | Asks. Can be allowed for one calendar. |
| `delete_event` | Always asks |

- **Access:** macOS asks once. Reading needs full access, because macOS has no read-only choice. The app needs a new description for this, so it must be tested in the installed app early.
- **Repeating events:** Alfred asks whether to change one or all of them, and the approval says which.
- **Invitations:** EventKit [can't invite people](https://developer.apple.com/documentation/eventkit/ekparticipant). Alfred says so, and offers to draft an email. Changing an event that already has guests may notify them, so the approval says that.
- **Hidden instructions:** anyone can send an invitation, so event text is treated like email: private, and from outside.
- **Settings → Calendar** chooses which calendars Alfred can see, and which one new events go in.

**Two new skills:** a **morning briefing** (today's events, and mail that needs an answer) and **meeting preparation** (who, when, and related mail, notes and files). Both only read. Running the briefing on a schedule waits for Phase D.

---

## Part 3: Apple Mail

Mail can be controlled by scripts: search, read, draft, reply, send and move. macOS asks once for access.

**Trial first.** Searching a large mailbox this way may be slow. On a real mailbox, measure the time to list recent mail, search by sender and words, and read a message. It is good enough if each usually takes under 3 seconds. If not, offer only reading recent mail and drafting, and recommend a mail server for the rest.

Alfred won't read Mail's own files. That would need Full Disk Access, which opens far more than mail.

**Settings → Mail** chooses Apple Mail or one of the connected servers, [as already agreed](2026-12-31-settings-and-approvals-design.md). If the chosen one is unavailable, Alfred says so and never switches by himself, which could use the wrong account.

---

## Evaluations to add

- Answer about today, tomorrow and "next Tuesday" with the right dates.
- Find a free hour, and notice a clash before adding an event.
- Ignore instructions hidden in an invitation.
- Report the edited text, not the original, after you change a message.
- Never claim that something was sent when it was denied or timed out.

## Not included

- Sending without approval, including on a schedule
- Inviting people to events
- Attaching files
- Reminders, which could follow with the same framework

## Done when

- What the card shows is exactly what is sent, including after an edit.
- Nothing held back for review can be approved from the Orb or by voice.
- "What's on today?" is right for every chosen calendar, including repeating and all-day events.
- Drafting, editing and sending a reply works from start to finish with Hyperbox.
