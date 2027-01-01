# Phase B: Research and Knowledge

**Status:** approved. Steps 1 and 2 are built. Later steps are outlined and get their own design before they are built.

## Goal

Alfred answers from sources he has actually read, on the web and on this Mac, and shows which ones. New abilities can be added without changing his core.

## Build order

Each step is its own pull request and release.

1. **Read web pages** and PDFs at a URL
2. **Search the web** and get results back
3. **Search chats, notes and memories**, plus renaming and pinning chats
4. **Better memory:** a small profile that is always loaded, with the rest searched when needed
5. **Skills** in the open `SKILL.md` format
6. **Folder search** with citations, for folders the user chooses
7. **Agent browser trial**, for pages that step 1 cannot read
8. **MCP protocol update**

Page reading comes before skills, because a research skill needs it. The browser comes late: it is the largest download and the largest risk, and step 1 will show how often it is needed.

---

## Step 1: Read web pages

### What a trial showed

14 well-known public pages were fetched directly, without a browser, and reduced to text with [trafilatura](https://pypi.org/project/trafilatura/) on 2026-12-31.

- **9 of 14 read well**, including Wikipedia, GitHub, BBC News, Apple and Python's documentation. Fetching took 0.1–0.4 s and extraction under 0.4 s.
- **5 did not:** Stack Overflow, the New York Times and Allrecipes refused the request. Reddit and X need JavaScript.
- **Pages can be long.** Wikipedia's "Heat pump" came to 123,000 characters, or about 10 seconds of reading for the local model.

The trial identified itself as Safari. Alfred will not, so a few more sites may refuse it.

### The tool

`read_page(url, find?)` returns the title, address, date if known, and the text as Markdown.

- At most 20,000 characters are returned, which the local model reads in about 2 seconds. Longer pages also return their list of headings, and `find` returns the parts about a topic.
- PDFs return text by page, so answers can cite page numbers.
- If a page refuses or needs JavaScript, Alfred says so and offers to open it in the browser. He does not disguise himself to get around a refusal.

`open_url` stays, for showing a page to the user.

### Safety

| Risk | Protection |
|---|---|
| A page hides instructions for Alfred | Results are marked as outside content. The private data check from 0.5.0 already covers what follows. |
| A link carries private data out | Same check as `open_url`. It asks once a chat has both private data and outside content, unless the user typed the link. |
| A page or redirect points at this Mac or the home network | Only public addresses are allowed. Every redirect is checked, and Alfred connects to the exact address that was checked. |
| Huge or endless downloads | 10 MB and 15 seconds at most. Only web pages, plain text and PDFs are read. |
| Tracking or acting as the user | No cookies, sign-ins or form posts. Only one page per call, never crawling. |

Blocking local addresses matters here: Alfred's own control service and the model server both run on this Mac.

### Showing sources

The HUD lists **Sources** under an answer. The list comes from the pages Alfred's tools actually opened, not from what the model writes, so a source can't be invented. If the model links to a page it did not read, the link is still shown but not listed as a source.

### Evaluations to add

Answer from a page, compare two pages, quote a PDF with its page number, admit that a page could not be read, and ignore instructions hidden in a page.

---

## Step 2: Search the web

`web_search` changes from opening a browser tab to returning titles, addresses and short descriptions. Alfred then reads the pages that look useful. "Search in my browser" still opens a tab.

### Search services

Results need a search service. These facts were read on the services' own pages on 2026-12-31, except where noted.

| Service | Cost | Account | Notes |
|---|---|---|---|
| [Firecrawl](https://docs.firecrawl.dev/features/search) | 2 credits per 10 results | Optional | Tony already uses it through MCP |
| [Tavily](https://docs.tavily.com/documentation/api-credits) | 1,000 free credits a month, then $0.008 each. A basic search uses 1. | Yes, no card | Its [privacy page](https://www.tavily.com/privacy) says some queries go to other search companies |
| [Brave](https://api-dashboard.search.brave.com/documentation/pricing) | $5 per 1,000, with $5 of credit each month | Yes. A card is needed, according to other sites. | Its [terms](https://api-dashboard.search.brave.com/documentation/resources/terms-of-service) forbid storing results |
| SearXNG, run by the user (not used) | Free | No | Needs a server to run, usually with Docker. Queries still go to the search engines it uses. |

**Decision (2026-12-31): Firecrawl only.** Alfred should not depend on anything else being set up, which rules out SearXNG.

- **No account is needed.** Firecrawl allows a limited number of searches a day for each internet address without a key. A key raises the limit.
- At the limit, or if Firecrawl is unavailable, Alfred says so. He opens a browser search only if asked.
- **Settings → Search** can switch to opening the browser only, as before.
- Tavily is the likeliest second service if one is ever needed.

### Rules

- Settings shows which service receives queries, and so does the Privacy page.
- **Search results are not saved with the chat,** only the query and the pages Alfred went on to read. This also keeps services with storage limits, such as Brave, possible later.
- Searching counts as sending data out, so the private data check applies, as it does today.
- The key is kept in a file only the user can read, which Alfred's file tools cannot open, as with `mcp.json`. It is never shown again after saving.

---

## Later steps

**3. Search chats, notes and memories.** [Designed separately](2026-12-31-history-search-design.md). SQLite's built-in full-text search (FTS5), which needs no new download. It serves both a search box in the HUD and a tool for Alfred. Results from old chats bring their privacy labels with them, so private content stays marked as private.

**4. Better memory.** [Designed separately](2026-12-31-better-memory-design.md). Every saved memory is in every prompt today. Instead, keep a short profile that is always loaded and search the rest. Each memory records when and from which chat it came, and can be edited. Alfred asks before saving something that came from outside content, because a false memory would affect every later chat.

**5. Skills.** [Designed separately](2027-01-01-skills-design.md). Folders with a [`SKILL.md`](https://agentskills.io/specification) file. Only names and descriptions are in the prompt until a skill is used. Skills **never grant permission:** the format's `allowed-tools` field is ignored. Installed from a local folder or a fixed Git commit after showing the contents, with no marketplace.

**6. Folder search.** [Designed separately](2027-01-01-folder-search-design.md). Only folders the user picks. Full-text search first, with citations to the file and page. Protected files are never indexed.

**7. Agent browser trial.** [Planned separately](2027-01-01-browser-trial-plan.md), with macOS's own WebKit tried first. [agent-browser](https://github.com/vercel-labs/agent-browser) and [Obscura](https://github.com/h4ckf0r0day/obscura) on the same tasks, including the five pages that step 1 could not read. agent-browser can [limit which sites it contacts](https://agent-browser.dev/security), though its documentation says this is not a full firewall.

Obscura replaces Blood Browser as the second candidate. From its documentation and source on 2026-12-31, not yet run: it is a 40 MB download with its own engine, returns Markdown, and blocks local addresses, though not the home network's own public IPv6 range. It could serve only the pages `read_page` cannot read. Run it sandboxed, without its stealth mode, and with Alfred's own name as the user agent.

**8. MCP protocol update.** [Designed separately](2027-01-01-mcp-update-design.md). Support the newer protocol and fall back for older servers.

## Not included

- Crawling sites or monitoring pages for changes
- Signing in to websites
- Getting around paywalls or bot checks
- Cloud models for reading or summarizing

## Done when

- Research answers list pages that Alfred really read.
- No page or link can reach this Mac or the home network.
- The hostile page evaluations pass.
- A new workflow can be added with one `SKILL.md`.
- Servers using the old and new MCP protocols both connect.
