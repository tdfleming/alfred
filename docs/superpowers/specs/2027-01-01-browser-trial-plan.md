# Phase B, step 7: Browser Trial

**Status:** finished. WebKit passed, so the others were not downloaded. [Results and design](2027-01-01-browser-reading-design.md).

## Goal

Choose how Alfred reads pages that need JavaScript, or decide that he shouldn't. This is a trial. Building the winner into Alfred is a separate step.

## Is a browser needed?

Yes, for about a quarter of pages. Alfred's reader was tried on 40 well-known public pages on 2027-01-01:

| Result | Pages |
|---|---|
| Returned text, not checked line by line | 25 |
| Says it needs a browser | 7: Reddit, X, Bluesky, Mastodon, crates.io, Apple's developer documentation, Excalidraw |
| **Nearly empty, but reported as read** | 3: YouTube, Instagram, Best Buy |
| Refused or sent a check instead of the page | 4: npm, Product Hunt, OpenTable, IMDb |
| No such page (the address was a guess) | 1: Target |

The third row is a fault in today's reader: Alfred could answer from a page he barely saw. It should be fixed whatever the trial decides.

Pages that refuse Alfred stay refused. He doesn't disguise himself, so a browser is not a way around them.

## The candidates

| | WebKit | agent-browser with Chrome | Obscura |
|---|---|---|---|
| What it is | The engine behind Safari, part of macOS | A control program from Vercel, plus Google's Chrome for Testing | A new engine, begun in April 2026 |
| Download | About 50 KB, to use it from Python | 22 MB + 202 MB | 40 MB |
| Security updates | Apple, with macOS | Google, but Alfred must ship each one | The project, but Alfred must ship each one |
| Contains a hostile page | Yes, in a separate restricted process | Yes, Chrome's own sandbox | No. Its [security policy](https://github.com/h4ckf0r0day/obscura/blob/main/SECURITY.md) says to add isolation |
| Can click and fill in forms later | With more work | Yes, its main purpose | Partly, and agent-browser calls its support experimental |

**WebKit is new to this plan.** For reading, it needs almost no download and nothing extra to keep up to date, so it goes first.

## Order

1. **Build the test bench.** No downloads.
2. **Try WebKit.**
3. **Stop there if it is good enough** (see below). Download the others only if it isn't.
4. **Otherwise, try agent-browser, then Obscura,** on the same pages.

agent-browser would still be the likely choice if Alfred later needs to act on websites. That can have its own trial then.

## Keeping it contained

**One checking proxy for all three.** Every candidate is set to send its traffic through a small proxy, written for the trial from `read_page`'s existing address checks. The proxy:

- refuses this Mac, the home network and the home network's own public IPv6 range
- connects to the exact address it checked
- records every site contacted

**Also:**

- A new, empty profile each time. No cookies, no sign-ins, and never your own browser profile.
- Each identifies itself as Alfred. No stealth features.
- Each is stopped after 30 seconds, with everything it started.
- Everything lives in one temporary folder, deleted afterwards. Nothing is installed system-wide or added to Alfred.

**Obscura also runs inside a macOS sandbox** that allows network access only to the proxy, and blocks reading your files. Chrome can't be wrapped the same way, because that would turn off its own stronger sandbox. For Chrome, the bench checks whether anything gets around the proxy.

## Downloads, if step 4 is reached

| File | From | SHA-256 |
|---|---|---|
| `agent-browser-darwin-arm64` 0.45.1 | GitHub, `vercel-labs/agent-browser` | `2d066f18d715ef7e89eb5bd4026cd2a266e9532c9e1dcd07fe018bdf87183fc7` |
| `chrome-mac-arm64.zip` 159.0.8154.112 | Google, `storage.googleapis.com/chrome-for-testing-public` | None published. Check Google's signature on the app instead. |
| `obscura-aarch64-macos-no-render.tar.gz` 0.3.0 | GitHub, `h4ckf0r0day/obscura` | `64b903e2f22e27190d3756a7997c9f2e26a03a4c43677f015e2027a913aabd56` |

A file that fails its check is deleted without being run. The Obscura build is the one without stealth features. Matching a checksum shows that the file is the one published, not that it is safe.

## What is measured

**Reading:** the 10 pages above that need JavaScript or came back nearly empty, plus 5 that already read well, three times each. For each page, a fact that is visible in a normal browser is written down first. A page passes if that fact is in the text.

**Safety:** pages made for the trial try to reach this Mac and the home network, redirect there, connect by WebSocket and WebRTC, download a file, open a pop-up, and never finish loading.

**Cost:** time for each page, and peak memory.

## Deciding

A candidate must pass **every** safety test. After that:

- **Good enough** means at least 7 of the 10 pages, all 5 ordinary pages, and usually under 5 seconds each.
- If more than one is good enough, prefer WebKit, then agent-browser. Obscura must be clearly better than both to be chosen, because it is the youngest and has no sandbox of its own.
- If none is, Alfred keeps offering to open such pages in your browser.

Some pages may show a sign-in screen to everyone. Those are recorded, and replaced with a similar page before counting.

## What you get

A short report with the results, a recommendation, and a design for the winner.

## Not included

- Signing in, clicking, or filling in forms
- Getting past bot checks or paywalls
- Changes to Alfred, apart from the nearly empty page fix, which gets its own pull request
