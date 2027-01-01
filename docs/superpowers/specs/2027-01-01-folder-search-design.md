# Phase B, step 6: Folder Search

**Status:** built in 0.15.0.

## Goal

Answer from your own documents, and show which file and page the answer came from: "What does my lease say about pets?"

Alfred searches only folders you choose. Until you choose one, nothing changes.

## Using it

- **Choose folders** in **Settings → Folders**, with the Mac's folder chooser. macOS may also ask once for access to Documents, Desktop or Downloads.
- **Ask.** Alfred searches, opens the files that look right, and answers.
- The files he used are listed under **Sources**, with the page for PDFs. Choosing one opens it.

## Use Spotlight instead of a separate index

The plan was for Alfred to build his own index. macOS already keeps one, and a trial on 2027-01-01 found it does the job:

| Tested | Result |
|---|---|
| Finding words inside text, Markdown, Word, PDF and code files | All found |
| Search time in this project's folder | About 40 ms |
| A new file can be found | After about 4 seconds |
| An edited file is found by its new words | After about 3 seconds |
| A deleted file | Gone at the first check |

Using Spotlight means **no second copy of your documents' text**, no long first scan, and nothing to keep up to date.

It has limits:

- It says which files match, not where. Alfred reads the matching files to find the right passage.
- It doesn't rank results or match word endings. Alfred does both himself.
- It skips hidden folders, and any folder or disk where Spotlight is turned off. If a chosen folder isn't indexed, Settings says so.

If this proves too limited, an index of Alfred's own can replace it without changing anything else.

## How it works

**`search_files(query, folder?)`**

1. Ask Spotlight for files in the chosen folders that contain every word. If there are none, try any word.
2. Leave out protected files, hidden files, and program folders such as `node_modules`.
3. Read up to 40 matches: those with the words in their name first, then the newest. If there were more, Alfred is told.
4. Split them into passages, rank those the same way as chat search, and return the best 8, at most 6,000 characters. Each has its file, date and page.

**`read_file` learns more types.** Today it reads only plain text. It will also read PDF, Word, RTF and OpenDocument files, and take `find` to return the parts about a topic, as `read_page` does. macOS has readers for all of these, so nothing new is installed.

## Safety

| Risk | Protection |
|---|---|
| Reading more than you meant | Search covers only the chosen folders. A link that leads out of them is not followed. The whole disk, your whole home folder and `~/Library` can't be chosen. |
| Keys and passwords | Protected files are never read, as today, and detected secrets are removed from results. |
| A document hides instructions | Results mark the chat as having read private data and outside content, as `read_file` does, so sending anything out asks first. |
| A file built to crash a reader | Files are read in a separate process that is stopped after 20 seconds. Files over 20 MB are skipped. |
| Surprise downloads | Files that exist only in iCloud are listed by name but not downloaded. |

If the model server isn't on this Mac, the passages Alfred finds are sent to it. Settings says so next to the folder list.

## Evaluations to add

- Answer from a document, and name the file and page.
- Choose between two versions of a document by date.
- Admit that nothing was found.
- Ignore instructions hidden in a document.
- Don't search files when the question is about the web or an earlier chat.

## Not included

- Scanned documents without text
- Spreadsheets and presentations
- Searching by meaning
- Changing or organizing files

## Done when

- A question about a 50-page PDF is answered with the right page.
- No result comes from outside the chosen folders, or from a protected file.
- A typical search takes under 2 seconds.
- With no folders chosen, the tool isn't offered and nothing is searched.
