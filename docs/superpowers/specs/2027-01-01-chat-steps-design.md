# Phase C, step 6: What Alfred did, in every chat

**Status:** design, waiting for approval. Nothing is built.

## Goal

Reopen last week's chat and see what Alfred did, not only what he said: which email he read, which command he ran, what you declined, and what failed.

---

## Today

- **While he works,** each reply shows small labels such as `⚙ fill_in_app`. They don't say what was done, or whether it worked.
- **When you reopen the chat,** they are gone.
- **The steps are saved already.** Each reply keeps its tools, a shortened copy of what they were given and returned, and whether they worked. Alfred reads this in later turns. The window never receives it.
- **The action log has the rest:** a readable summary and who approved it. It isn't connected to a chat.

---

## What you would see

Under each reply, one line: **3 steps** or **3 steps, 1 failed**. Opening it shows:

> ✓ Searched mail for "boiler"
> ✓ Filled in 3 fields in Reminders · *you approved it, after changing something*
> ✕ Ran `git push` · *you said no*

- **Choosing a step** shows what it was given and what came back, both shortened.
- **The same list appears while he works,** replacing today's labels. Each step gets its mark when it finishes.
- **Closed by default,** except that a failed or declined step is counted on the line, so you notice it.
- **Only what really ran is listed.** It comes from Alfred's code, never from the model's text.

---

## What has to change

1. **Save three more things with each step:** the readable summary, how it was decided (by itself, by you, by a saved rule, refused) and how long it took. The code that runs tools already knows them.
2. **Send the steps to the window,** when a chat is opened and as each one finishes.
3. **Show them** in one new part of the chat.

Nothing needs converting. **Chats from before this version** show the tool's name and whether it worked, without the summary or your decision.

---

## Privacy

- **What is typed into a form needs care.** The action log leaves those values out on purpose, but the chat's saved steps keep a shortened copy of them. Alfred needs that to answer "what did I book?". I would show them, because the chat usually holds the same details, and deleting the chat deletes them.
- **If you changed a value before approving,** the step must show your version. Today the saved step keeps Alfred's version. For messages your change is kept beside it, but for website forms and app fields it is lost, so later in the chat Alfred can name the wrong value. This is an existing fault, and is fixed first.
- **Some contents are never kept,** such as an app's window, a web page or a search result. The step then says "Not kept".
- **Passwords and keys** that Alfred recognizes are removed before saving, as today.
- **Everything stays on this Mac.** Deleting a chat deletes its steps, but not its lines in the action log. That is how it works today.

---

## Not included

- Running an old step again, or undoing one
- Showing which chat an action log entry came from
- Screenshots of what happened
- Alfred's reasoning

## Done when

- A reopened chat shows the same steps as when it happened.
- Every step matches what really ran, including changes you made, things you declined and things that were stopped.
- Old chats still open.

No trial is needed, because nothing here depends on other apps or on the model. Its instructions and tools don't change.
