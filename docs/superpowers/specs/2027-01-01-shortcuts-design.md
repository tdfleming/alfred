# Phase C, step 5b: Shortcuts

**Status:** design approved, then put on hold on 1 January 2027, before the trial. Nothing is built or tried.

## Goal

"Run my Leaving Home shortcut." "Log 20 minutes of reading." Alfred finds the right shortcut from Apple's Shortcuts app, asks, runs it, and reports what it returned.

For something you do often, this is more dependable than pressing buttons in an app, because it doesn't depend on how the app looks.

---

## How it works

macOS includes a `shortcuts` command that lists and runs shortcuts, so nothing has to be installed.

| Tool | What it does | Approval |
|---|---|---|
| `list_shortcuts` | Returns the names of your shortcuts, optionally only those matching some text | None. Marks the chat as holding private data. |
| `run_shortcut` | Runs one, optionally with text as its input, and returns its text result | Asks. Can be allowed for this chat or always, for that one shortcut. |

- **Names reach the model only when it asks for the list,** not in every chat.
- **The name must match exactly one shortcut.** Otherwise Alfred lists the similar ones and runs nothing.
- **Alfred reports only what came back.** Many shortcuts return nothing. Then he says that it finished, not that it did what its name suggests.

---

## The main risk

**Alfred can't see what a shortcut does.** macOS gives him only its name. It may send messages, delete files or run scripts, so it can also do things that are off limits to Alfred himself.

- **The card says so,** and shows the name and the full input text, which you can change.
- **Always allow is tied to the shortcut's identifier, not its name.** A different shortcut given the same name asks again.
- **Editing is not noticed.** If you change an allowed shortcut, it stays allowed. The card says this before you choose Always.
- **Text can carry private data out.** In a chat that has read both private and outside content, running with input asks again, even for an allowed shortcut. Alfred already has this rule for other tools that can send.
- **A result is treated as outside content,** because it may come from a web page or message. Instructions in it are not followed.
- **The command tool must not be a way around this.** Today Alfred could run `shortcuts run` as an ordinary command. That and `shortcuts://` links would be refused there, pointing to the new tool.

---

## When a shortcut waits

Apple says the command pauses when a shortcut asks for input. It would otherwise wait forever.

- Alfred waits up to 60 seconds, then stops waiting and tells you that it may need an answer on screen.
- The emergency stop ends the wait at once.
- **Unknown:** whether ending the command also ends the shortcut. Until the trial shows that it does, Alfred says "it may still be running", and never runs it a second time by himself.

---

## The trial

Most of this can be tested with a stand-in for the command. Five things need real shortcuts:

1. Does ending the command stop the shortcut?
2. What happens when one asks a question, shows an alert or fails?
3. Does text go in and come out unchanged, including accents, emoji and several lines?
4. Are identifiers stable when a shortcut is renamed or edited?
5. Which app does macOS name in its permission prompts?

**This needs about five minutes from you,** in the Shortcuts app. Make a folder called **Alfred test** with these four shortcuts:

| Name | Actions |
|---|---|
| Alfred test echo | **Stop and Output**, with Shortcut Input as the output |
| Alfred test ask | **Ask for Input**, then **Stop and Output** with the answer |
| Alfred test wait | **Wait** 90 seconds, then **Show Notification** |
| Alfred test fail | **Get File**, for a file that doesn't exist |

I would list only that folder, so I don't see the names of your other shortcuts, and run only these four. For question 4, I would ask you to rename one. You can delete the folder afterwards.

Then your local model is tested with made-up shortcuts: does it pick the right one, pass the right text, admit when nothing came back, ignore instructions in a result, and stop after a no? I would also rerun the full evaluation, because two more tools can affect other tasks.

---

## Not included

- Making, editing or deleting shortcuts
- Giving a shortcut files, or getting files back. Text only at first.
- Running one on a schedule, which belongs to Phase D
- AppleScript

## Done when

- Alfred runs the right shortcut by voice or text, and says truthfully what came back.
- Nothing runs without your approval, or a rule you saved for that shortcut.
- One that waits or fails ends with a clear message, and is never run twice.

## Sources

- Apple: [Run shortcuts from the command line](https://support.apple.com/guide/shortcuts-mac/run-shortcuts-from-the-command-line-apd455c82f02/mac)
- Apple: [Adjust privacy settings](https://support.apple.com/guide/shortcuts-mac/adjust-privacy-settings-apd961a4fc65/mac)
- The command's own help on macOS 27.3, which shows that it accepts identifiers
