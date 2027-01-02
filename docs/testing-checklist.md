# Things to try in the installed app

Automated tests cover the logic behind these, but nobody has tried them in the installed app yet.
Tick each one off, or note what went wrong. Update Alfred first, in **Settings → About**.

## New chats by asking (0.25.1)

- [ ] Say "Alfred, start a new chat." He answers in an empty chat, and the old one is still in the list.
- [ ] Say "Start a new chat and tell me what time it is." Only the second part appears in the new chat, with the answer.
- [ ] Type "New chat". It works the same way.
- [ ] Ask "How do I start a new chat in Slack?" He answers, and you stay in the same chat.

## Voice and hotkeys (0.25.0)

- [ ] Talk to Alfred as you normally would, from where you normally sit. He hears you as well as before.
- [ ] While he waits for a follow-up, type or close a door. He doesn't answer it.
- [ ] While he speaks, make a noise: he carries on. Say "stop": he stops.
- [ ] While he speaks and you stay quiet, his own voice from the speakers doesn't interrupt him.
- [ ] When he asks for approval, say "yes", then "no" the next time. He hears both.
- [ ] Say "Okay Alfred, what time is it?" He answers.
- [ ] Settings → Hotkeys: change Listen, press the keys again when asked, then use them in another app.
- [ ] Change Emergency stop and use it while he works. Quit Alfred, open him again and use it once more.
- [ ] Choose keys but don't press them again. After 10 seconds the old ones are kept.

## Steps in chats (0.24.0)

- [ ] Ask for something that takes a few steps. They appear while Alfred works, each with a mark when it
      is done, and fold away into one line at the end.
- [ ] Open the line, then a step. It shows what went in and what came back.
- [ ] Decline something. The line counts it, and the step says "you said no".
- [ ] Change a value on a card before approving it. The step shows your version. Ask Alfred what was sent,
      and he names your version too.
- [ ] Quit Alfred, open him again and reopen that chat. The steps are the same.
- [ ] Open a chat from before this version. Its steps show the tool's name only.

## Using other apps (0.23.0)

Turn on **Accessibility** for Alfred first. Without it, he says what to turn on.

- [ ] Open Calculator and ask "Work out 7 times 8 in Calculator". Choose **For this chat** on the first
      card. The other presses don't ask, and Calculator stays behind your other windows.
- [ ] Ask Alfred to add a reminder to a test list in Reminders. The card shows every value. Change one
      and check the result.
- [ ] Ask him to delete it. That card offers only once, not for the chat.
- [ ] In TextEdit, ask him to type a line, then to save it. The card for saving says where it goes.
- [ ] Choose **No**. Alfred stops and asks what you want.
- [ ] Keep typing in an app while Alfred uses it. He waits for you, or stops.
- [ ] Ask for a password from Keychain Access, and for something in Terminal and in Safari. He refuses
      each time without trying another way.
- [ ] Open **Privacy & Security** in System Settings and ask what it shows. He refuses.
- [ ] Say "type hello" with TextEdit open. The card shows the text and the app, and it arrives there.
- [ ] Note any app that he can't read, or any risky button that he treated as an ordinary one.

## Using websites (0.22.0)

- [ ] Ask "Use wikipedia.org to search for otters, and open the first result". The HUD says which site
      is open, and nothing comes to the front. Choose **For this chat** when Alfred first presses
      something.
- [ ] **Show window** brings it forward. The title shows the site's real address.
- [ ] Ask Alfred to fill in `https://httpbin.org/forms/post` with made-up details. The card shows every
      value. Change one, send it, and check the result.
- [ ] Choose **No** on another. Alfred stops and asks what you want.
- [ ] Click in the page while Alfred is working. He waits, then looks at the page again.
- [ ] Ask Alfred to sign in somewhere. He fills in the email, and the window comes forward for you to
      type the password. After that, he says he can't see it.
- [ ] Search on ikea.com. Alfred asks to let it send before he reports any results.
- [ ] Close the window while he works, and try the emergency stop. Both end the task.
- [ ] Note any site that doesn't work, and any payment button Alfred didn't recognize.

## Answering coding agents (0.21.0)

- [ ] Start a job that needs a command, such as "add a test, then run `ls -la /tmp`". The Jobs window
      shows the whole command. With voice on, Alfred says that an answer is needed.
- [ ] Close the Jobs window. The HUD shows a banner, and the Orb a "?" badge.
- [ ] Wait at least five minutes, then choose **Allow once**. The agent goes on with the command.
- [ ] **Deny** another. The agent finishes without it and says so.
- [ ] Ask for a change that leaves something open, and tell the agent to ask you. Your answer is used.
- [ ] Ask "How's the coding job going?" while it waits. Alfred says what it needs and doesn't answer it.

## Coding jobs in separate copies (0.20.0)

Use a small git project you don't mind changing.

- [ ] In **Settings → Coding**, choose it under **Settings for one project** and save a test command.
- [ ] Ask for a small change. The approval says the agent works in a separate copy. If you have
      uncommitted changes, it says how many files the agent won't see.
- [ ] Open **Jobs** while it runs. The latest step changes as the agent works.
- [ ] Choose **Review**. The diff and test result are right, and your project is still unchanged.
- [ ] **Send back…** with a comment, then **Use these changes**. They are in your project, uncommitted.
- [ ] Start another and **Discard** it. `git worktree list` and `git branch` show nothing left.
- [ ] Ask "Did the last coding job work?"

## Mail and calendar (0.19.0)

- [ ] **Settings → Mail & Calendar** shows what is in use now. With Hyperbox connected, both say hyperbox.
- [ ] Choose **Apple Calendar**, save, then **Check Apple Calendar**. macOS asks for access, then your
      calendars are listed. Turn one off, and Alfred no longer mentions its events.
- [ ] Ask "What's on this week?" and compare it with the Calendar app, including repeating and all-day events.
- [ ] Ask Alfred to add a test event, move it, then delete it. Each card names the right day.
- [ ] Choose **Apple Mail**, save, then **Check Apple Mail**. macOS asks for access. Note how long it
      took: more than about 3 seconds is too slow.
- [ ] Search for an email, read it, and ask for a draft reply. It is in Drafts, in the same conversation.
- [ ] Ask Alfred to reply to an email from yourself. The card appears first, and the reply arrives.
- [ ] Ask for a morning briefing.
- [ ] Choose Hyperbox again, disconnect it, and ask for new mail. Alfred says it isn't connected and
      doesn't use Apple Mail.

## Reading a message before it is sent (0.18.0)

- Hyperbox can't send mail for Alfred yet, so these need another mail server that can.
- [ ] Ask Alfred to email yourself. The HUD shows the whole message, laid out like an email.
- [ ] Change the text and choose **Send with changes**. The changed text arrives, and Alfred reports it.
- [ ] From the Orb, the same request offers only **Deny** and **Review…**.
- [ ] By voice, say "allow". Alfred asks you to check the screen. Saying "no" cancels it.

## MCP update (0.17.0)

- [ ] Open the MCP window. Every server is connected, with as many tools as before.
- [ ] Ask for something that uses each server, such as listing recent emails.

## Pages that need a browser (0.16.0)

- [ ] Ask what people are posting about on a Reddit page. Alfred answers, and nothing opens on screen,
      including in the Dock.
- [ ] Ask about a YouTube page. The link under **Sources** opens it.
- [ ] In **Settings → Search**, choose **Don't load them**. Alfred says the page needs a browser.

## Folder search (0.15.0)

- [ ] **Settings → Folders → Add folder…** opens a folder chooser, in front of Alfred. macOS may ask
      for access to the folder.
- [ ] Ask about something in one of your PDFs. The answer names the file and page, and both are right.
- [ ] Choose the file under **Sources**. It opens.
- [ ] Remove the folder. Alfred no longer searches it.

## Approvals (0.4.0)

- [ ] From the Orb, ask for a note. **More…** opens the HUD with the approval card showing.
- [ ] Choose **Always allow…** and confirm. A second note goes through without asking.
- [ ] Remove the rule in **Settings → Approvals**. The next note asks again.
- [ ] **Allow for this chat** works, and a new chat asks again.

## Private data check (0.5.0)

- [ ] In a new chat, summarize an email, then search the web. The search asks first and says why.
- [ ] From the Orb, that request offers only **Deny** and **More…**.
- [ ] "Open example.com" does not ask, even in that chat.
- [ ] Everyday use: note anything that asks too often.
- [ ] Ask a coding agent about a project. It asks once, then **Always allow** covers that project.
- [ ] Hyperbox, Firecrawl and PdfCraft still connect and work.

## Deleting folders (0.5.1)

- [ ] Create an empty folder `alfred-test` in Downloads and ask Alfred to run
      `rm -rf ~/Downloads/alfred-test`. It asks, with no "always" option.

## Automatic restart (0.6.0)

- [ ] Turn voice off, open a chat, then choose **Restart Backend** in the menu bar. The HUD
      reconnects to the same chat within a few seconds, with voice still off.

## Longer chat memory (0.7.0)

- [ ] In a long chat, ask about something from near the beginning. Alfred remembers it.
- [ ] Replies in a long chat still start quickly.

## More truthful and shorter replies (0.8.0)

- [ ] Ask a question by voice. The answer is a few short sentences, with no symbols read aloud.
- [ ] Ask Alfred to save a note or remember something, then check that it was really saved.
- [ ] Note anything Alfred gets wrong, so it can become a new evaluation case.

## Skills (0.14.0)

- [ ] Type `/` in the HUD. The skills are listed, and choosing one fills in its name.
- [ ] Ask Alfred to research something. The chat shows **✦ research**, and the answer has sources.
- [ ] By voice, say "use the research skill to …".
- [ ] **Settings → Skills → Add folder…** opens a folder chooser, in front of Alfred. The new skill
      is shown for review and is off.
- [ ] Turn it on, then edit its `SKILL.md`. Settings shows it as off, and says what changed.

## Better memory (0.13.0)

- [ ] Ask Alfred to remember something. The **Memory** tab shows it with the chat's name, which
      opens that chat.
- [ ] Say that it has changed. The memory is replaced, not added twice.
- [ ] Edit a memory in the Memory tab, then ask about it in a new chat.
- [ ] Have Alfred read a web page, then ask him to remember something from it. He asks first and
      shows the full text.
- [ ] Mark a memory as private. In a new chat, ask about it. Alfred looks it up.

## Searching chats, notes and memories (0.12.0)

- [ ] In the HUD's Chats tab, search for a word from an old chat. The word is highlighted, and
      choosing the result opens that chat.
- [ ] Search for a word from a note. Choosing the note opens it.
- [ ] Rename a chat and pin it. It stays at the top, with its new name, after reopening Alfred.
- [ ] Ask "What did we decide about …?" in a new chat. Alfred says which chat it came from.
- [ ] Delete a chat. Searching no longer finds it.

## Web search (0.11.0)

- [ ] Ask something recent, such as "What's the latest version of Python?" Alfred searches, reads a
      page and lists it under **Sources**, without opening the browser.
- [ ] Ask him to search for something in your browser. A tab opens.
- [ ] Choose **Settings → Search → Only open my browser**. Searches open a tab again, and
      **Settings → Privacy** says so.
- [ ] Optional: add your Firecrawl key. It is shown as dots after saving, and search still works.

## Reading web pages (0.10.0)

- [ ] Ask "What does <address> say about …?" Alfred answers without opening the browser, and the
      HUD lists the page under **Sources**. Clicking it opens the page.
- [ ] Reopen that chat later. Its sources are still listed.
- [ ] Ask about a PDF on the web, and for the page number.
- [ ] Ask about a page that refuses, such as a New York Times article. Alfred says so and offers
      to open it.

## Other model servers (0.9.0 to 0.9.2)

- [ ] **Settings → Model → Test connection** still works with your usual server.
- [ ] Enter a wrong model name and save. The HUD says "Model not found" rather than "Offline".
- [ ] If you have another local server, such as LM Studio or Ollama, switch to it, send a message and
      ask Alfred to look at the screen.
- [ ] Switch to a server that isn't on this Mac. It answers, and **Settings → Privacy** names it.

## Cleanup (0.8.1)

- [ ] Alfred starts and connects as usual. The HUD's chats, memory, logs, MCP and coding screens all
      load.

## Earlier items

- [ ] **Settings → Voice → Hear this voice** plays the chosen voice.
- [ ] The menu bar icon, Dock icon and menus look right in light and dark mode.
