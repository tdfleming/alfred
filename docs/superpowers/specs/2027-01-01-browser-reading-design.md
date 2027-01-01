# Phase B, step 7: Reading Pages That Need a Browser

**Status:** built in 0.16.0. The [trial](2027-01-01-browser-trial-plan.md) is finished, and WebKit passed. agent-browser and Obscura were not downloaded.

## Goal

Alfred reads pages that need JavaScript, such as Reddit, X and YouTube, without opening your browser.

## Trial results

Run on 2027-01-01 with macOS 27.3. Images, video and fonts were blocked.

| Test | Needed | WebKit |
|---|---|---|
| Problem pages | 7 of 10 | **9 passed all three times.** Reddit loaded every time, but one check of three missed a comment count. |
| Ordinary pages | 5 of 5 | 5 of 5, three times each |
| Time for each page | Under 5 s | 2.2–4.6 s |
| Memory | Not set | 136–911 MB, released afterwards |
| Safety | Every test | Passed, after adding a second protection (below) |

Changes made during the trial:

- **Two pages were replaced.** Instagram shows a sign-up screen to everyone, so Threads took its place. The Best Buy address didn't exist, so a working one was used.
- **Three expected facts were wrong** (X, Mastodon and YouTube). They were written from memory, then corrected from screenshots of the loaded pages.

### What the safety tests found

**A proxy alone does not protect this Mac.** WebKit ignores it for this Mac's own address. Without further protection, a test page made 75 connections to a service on this Mac and could read the replies. The model server and Alfred's own control service would both have been exposed.

WebKit's **content rules** block addresses before any connection. With them, the same page made none. That covers redirects, frames, forms, WebSockets, workers and video streams, and 14 ways of writing a local address.

**A hostile page used 7.4 GB of memory in 9 seconds,** so Alfred needs a limit.

Also confirmed: no downloads, pop-ups or access to files; nothing keeps running if the reader is killed.

**Not tested:** other macOS versions, and whether WebKit looks up site names outside the proxy.

## How it works

`read_page` stays one tool.

1. Fetch the page directly, as today. This is quicker and runs no scripts.
2. If it needs a browser, or sent only its menus, load it in WebKit.
3. Return the text as usual, and list it under **Sources**.

Pages that **refuse** Alfred are not retried. He still identifies himself as Alfred.

The usual text extraction dropped the key fact on 5 of the 10 problem pages, because it expects articles. For pages loaded this way, Alfred gets all the visible text, with `find` for long pages.

## Safety

| Risk | Protection |
|---|---|
| Reaching this Mac or the home network | Content rules block local addresses, and a proxy inside Alfred checks every other site, as `read_page` does. If either can't be set up, the page isn't loaded. |
| Hostile scripts | WebKit runs them in its own restricted process, patched with macOS. |
| Using up memory or time | Stopped at 1.5 GB or 20 seconds. One page at a time. |
| Tracking | A new, empty profile each time. No cookies or sign-ins are kept. Images, video, fonts and WebRTC are off. |
| Hidden instructions | Marked as outside content, as today. |

**A privacy difference:** running a page's scripts contacts other companies' servers too, such as advertising and analytics. The trial pages contacted 1 to 24 sites each. They see your internet address, as they would in Safari without a blocker. **Settings → Search** gets a switch, on by default, and the Privacy page explains this.

## Limits

- Needs macOS 14 or later. On older versions, Alfred keeps offering to open the page in your browser.
- Turning off WebRTC and reading memory use rely on WebKit features that Apple doesn't document. If an update removes one, Alfred stops loading pages this way instead of loading them unprotected.
- A page that gives some real text directly is not loaded again, even if its scripts would show more. Threads is an example.
- Reddit first sends a small script that checks for a browser. Running the page's scripts answers it, as any browser would. Alfred still identifies himself, and a site that refuses him is left alone.
- It only reads. Clicking and filling in forms are planned for Phase C and may need agent-browser, with its own trial.

## Tests to keep

The hostile pages become automated tests, so a macOS update that weakens a protection is noticed. Evaluations: answer from a page that needed a browser, and admit when one still can't be read.

## Done when

- Alfred answers questions about a Reddit thread and a YouTube page, and lists them as sources.
- Every hostile page test passes, including the memory limit.
- With the switch off, nothing changes from today.
