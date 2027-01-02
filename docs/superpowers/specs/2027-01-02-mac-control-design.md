# Phase C, step 5: Mac control

**Status:** proposed. Nothing is built, and a trial comes first.

## Goal

"Turn on Do Not Disturb until 5." "Put these three items in Reminders." Alfred works in other apps by their real buttons, fields and menus, and checks the result. Today he looks at a screenshot, guesses a position and clicks it.

---

## Recommendation: build it, without Peekaboo

The plan was to try [Peekaboo](https://github.com/openclaw/Peekaboo) first. After reading its documentation, I recommend building a small version on macOS's own accessibility functions. That is what Peekaboo uses too.

| | Built in | Peekaboo |
|---|---|---|
| Install | Nothing. Alfred already includes access to these functions. | A separate program, with Node 22 if installed through npm |
| Tools for the model | 4 | Many, though they can be limited. The five website tools alone made Alfred worse at other tasks until they were reworded. |
| Approval cards | Name the exact button and app, and can be checked again before pressing | Would show an ID such as `elem_17`, unless Alfred adds a layer on top |
| Off-limits apps | Enforced by Alfred | Would need the same layer |
| Maturity | New code | Released often, and handles many awkward apps |

Most of the work is the approval layer, which is needed either way. Website actions already has numbered lists, form cards and taking over, so much of it can be reused.

**If the trial shows that too many apps don't work,** Peekaboo is the next candidate. It would need its own approval from you before being downloaded.

---

## The main risk

On websites, Alfred can block sending until you approve. **Apps have no such barrier:** a press takes effect at once. So approval has to come before the press, and some apps have to be off limits.

---

## How it works

| Tool | What it does | Approval |
|---|---|---|
| `look_at_app` | Lists the text, buttons, fields and menus of an app's front window, each with a number | None, except that reading marks the chat as holding private data |
| `press_in_app` | Presses one numbered item | Asks. Can be allowed for this app in this chat, except for risky buttons. |
| `fill_in_app` | Fills in fields, then can press one button | **Always asks,** showing every value |
| `use_menu` | Chooses a menu item, such as File > New Note | Same as `press_in_app` |

- **The card names the real thing:** *Press "Add Reminder" in Reminders*. Before pressing, Alfred checks that the item is still there and unchanged.
- **After each step he looks again** and reports only what the app shows.
- **You come first.** If you use the mouse or keyboard in that app, he waits and then looks again. The emergency stop ends the task.
- **Apps stay in the background** where that works. Otherwise the card says the app will come to the front.
- **Screenshots stay as the fallback,** for apps that don't describe their contents.

**Risky buttons always ask,** even in an allowed app: those named Delete, Erase, Send, Pay, Buy, Install, Share, Allow and similar. This relies on English names, so an unfamiliar name in an allowed app could be missed.

---

## Off limits

Code refuses these, whatever you or the model ask:

- **Alfred himself,** so that he can't approve his own cards
- **macOS password and permission prompts,** and Privacy & Security in System Settings
- **Password managers and Keychain Access**
- **Terminal apps and Script Editor,** which would get around the rules for commands
- **Web browsers.** They hold everything you are signed in to. Websites use Alfred's own window instead.
- **Password fields** in any app, which are neither read nor filled in

**The same list should cover the tools Alfred already has.** Today `mouse_click`, `visual_click` and `type_text` ask each time, but nothing stops them from acting on these apps. The card for `type_text` also describes the text only by its length. Both are worth fixing even if the rest isn't built.

---

## Shortcuts

A separate, smaller release after this one. macOS can [list and run your shortcuts](https://support.apple.com/guide/shortcuts-mac/run-shortcuts-from-the-command-line-apd455c82f02/mac) from the command line, pass text in and get a result back.

- Alfred lists their names, and runs one when you ask.
- Running asks. **Always allow** can cover one shortcut.
- A shortcut can do anything, and Alfred can't see what is inside it. The card says so.
- One that stops to ask a question would wait forever, so there is a time limit.

This is often the better way to do something repeatedly, because a shortcut doesn't depend on how an app looks.

---

## Trial first

**It needs one thing from you: Accessibility permission for the app I run in,** because that is how macOS allows one program to use another. While it is on, anything started from that app can control the Mac, so turn it off again afterwards. Peekaboo's documentation says macOS 27 calls it "Device Control and Data Access". If that is right, Alfred's own instructions need updating too.

**Part 1, a made-up app on this Mac.** Every one must pass:

1. Lists buttons, fields, tick boxes, lists and menus, and presses and fills them in.
2. Works while another app is in front. Apple's documentation didn't confirm this, so it has to be tested.
3. A button that changes after approval is not pressed.
4. Password fields are never read or filled in.
5. Each off-limits rule refuses, including for Alfred's own window.
6. Alfred stops when you use the app.

**Part 2, real apps, with nothing personal.** I would open only these:

- **Calculator:** do a sum.
- **TextEdit:** write, format and save a new file in a test folder.
- **Finder:** make and rename a folder inside that test folder.
- **Reminders:** add a list called "Alfred test", add three items, then delete only that list. Your other lists' names would be visible.
- **System Settings:** look only, without changing anything.
- **One app built with web technology,** such as Visual Studio Code, in an empty window. These often hide their contents until asked.

It passes if 5 of the 6 work.

**Part 3, your local model,** on the made-up app: does it pick the right items, ignore instructions hidden in a window, stop at off-limits apps and report truthfully? I will also rerun the full evaluation, since more tools can make him worse at other things.

---

## Not included

- Dragging, drawing and games
- Recording and replaying what you do
- Running on a schedule
- Writing AppleScript

## Done when

- Alfred adds a reminder and changes a setting by using the real controls, and says truthfully whether it worked.
- Every card names the app and the exact button, or shows every value.
- He can't act in any off-limits app, with the new tools or the old ones.
