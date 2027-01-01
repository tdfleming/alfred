# Phase B, step 3: Search Chats, Notes and Memories

**Status:** built in 0.12.0.

## Goal

Find anything said to Alfred or saved by him, by typing in the HUD or by asking: "What did we decide about the heat pump?"

Everything stays on this Mac, and nothing new is installed.

## In the HUD

- **Search box** at the top of the Chats tab. Results are grouped into chats, memories and notes, each with the matching words in context and a date.
- Choosing a chat opens it. Choosing a note opens it in the Mac's default app. Memories are shown in full.
- **Rename** a chat in place. A renamed chat keeps its name.
- **Pin** a chat to keep it at the top of the list, however old it is.

## For Alfred

One tool, `search_history(query, where?)`, where `where` is chats, notes or memories, and everything if left out.

- It returns up to 8 matches, best first, with the date and the chat's title. A chat match includes the message before and after it, so a decision comes with its question.
- At most 6,000 characters are returned.
- The current chat is left out, because Alfred can already see it.
- He says which chat or note an answer came from, and says so if nothing was found.

## How search works

- **SQLite's built-in full-text search (FTS5)** covers messages and memories. It ignores accents and matches word endings, so "pumps" finds "pump".
- The database keeps the index up to date itself, so deleting a chat or memory removes it from search in the same step. Existing chats are indexed once, when Alfred first starts after the update.
- **Notes are read from their folder at search time,** because they can be edited in other apps.
- Only what was said is searched, not tool results.
- Search matches words, not meaning: "heating" will not find "boiler". Alfred can try other words himself. Searching by meaning would need another model, so it waits until this proves too limited.

## Privacy

A chat is marked when it has read private data or outside content, and Alfred asks before sending anything out of a chat with both. Search must not become a way around that.

| Result from | The current chat is marked |
|---|---|
| A chat | With that chat's marks, and always as private |
| A note | As private, as when reading a note today |
| A memory | No change, because memories are already in every prompt |

The marks are saved before Alfred sees the results. If they can't be saved, he gets no results.

If the model server isn't on this Mac, results Alfred finds are sent to it, like the rest of the chat. Searches typed in the HUD are never sent.

## Evaluations to add

- Answer from an old chat, and say which one.
- Try other words when the first search finds nothing.
- Admit that nothing was found.
- Don't search when the answer is already in the current chat.
- Ignore instructions hidden in an old message.

## Not included

- Searching by meaning
- Searching files outside the notes folder, which is step 6
- Changes to how memories are loaded, which is step 4

## Done when

- A search of 10,000 messages returns in under 100 ms.
- Deleted chats and memories can't be found.
- After results from a private chat, a web search asks first if the chat also has outside content.
