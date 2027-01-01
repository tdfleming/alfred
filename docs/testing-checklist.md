# Things to try in the installed app

Automated tests cover the logic behind these, but nobody has tried them in the installed app yet.
Tick each one off, or note what went wrong. Update Alfred first, in **Settings → About**.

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
