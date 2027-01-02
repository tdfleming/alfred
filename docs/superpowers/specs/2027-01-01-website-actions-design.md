# Phase C, step 4: Website actions

**Status:** built in 0.22.0, after a trial that missed one target. See [Trial results](#trial-results) and [As built](#as-built).

## Goal

"Find a table for four on Friday, and fill in the booking." Alfred works through a website in a window you can watch. He shows you exactly what he is about to send, and sends nothing until you approve it.

---

## The main risk

A web page can contain text written to mislead Alfred, and buttons can do anything, whatever they are labelled. So safety can't depend on the model judging a page correctly, or on a button's name.

Instead, **sending is blocked until you approve it.** Reading a page mostly uses one kind of request (`GET`). Submitting a form, placing an order or deleting something normally uses others (`POST`, `PUT`, `PATCH`, `DELETE`).

The trial showed that WebKit's own rules can't do this alone. Its `request-method` rule works for forms, but treats every request from a script as a `GET`. So there are three parts:

| What sends | What stops it |
|---|---|
| Forms and links | Alfred checks each page change, by kind and address |
| Scripts: `fetch`, `XMLHttpRequest`, `sendBeacon` | Replaced before the page's own code runs, in every frame. Each asks Alfred first. |
| Workers, WebSockets, WebRTC and pings | Turned off, because the checks above can't see inside them |

This isn't complete protection:

- Some sites use `POST` just to show results. In the trial this was 4 of 10.
- A `GET` request can carry data in its address, so a page can still report what it sees. This is why nothing is typed before approval.
- Some badly made sites change things with a plain `GET` link.
- A page can send what is typed into it straight away, before any button is pressed.

The rules below cover these.

---

## How it works

**A visible window.** Pages open in Alfred's own browser window, in a separate process like today's page reader. It doesn't come to the front by itself. You can watch, scroll, or take over at any time, and Alfred stops acting while you do. Closing it ends the task, and so does the emergency stop.

**Alfred's tools:**

| Tool | What it does | Approval |
|---|---|---|
| `open_page` | Opens a page, or follows a link | As for opening links today: asks once the chat has read private data and outside content |
| `look_at_page` | Lists the text, links, buttons and fields | None |
| `press_on_page` | Presses a button, tab or menu | Asks. Can be allowed for this site in this chat, with sending still blocked. |
| `fill_in_form` | Fills in fields, then presses one button | **Always asks,** on screen only |

**One card for a whole form.** Nothing is typed until you approve, because a page can read each key as it is typed. The card shows:

- the site's real address, and a warning if the form sends somewhere else
- every field Alfred will fill in, which you can change
- other fields that are already filled in or ticked, such as "send me offers"
- the button he will press

The trial showed these are needed. Code must enforce them, not the model. The two card warnings haven't been tried yet:

- A choice that isn't made, such as a time, is refused first. If Alfred tries again, the card warns you at the top and you decide. Alfred can't mark it as optional himself: in the trial he did, wrongly.
- Sending the same form twice gets a warning: "You already sent this."
- After you decline a form, Alfred can't ask again until you reply.
- Any form with a password, code or card field is left for you to send, whatever its button says.
- On a long page, Alfred always gets the form fields, even if the rest is cut.

After approval, Alfred checks that the page, fields and button are still the same. If not, he stops. Sending is then allowed for that one press, and blocked again once the page settles.

**If pressing something needs to send,** the block stops it. Alfred says so and asks, rather than trying another way.

**If a site needs to send just to show results,** Alfred asks once: "Let ikea.com send while Alfred looks around?" This lasts for that chat. It opens only that site's scripts: forms still need their own card. It also weakens the protection, because a script can place an order too, so **every button press on that site then asks.**

**If anything was blocked, Alfred is told.** Otherwise he would believe the page: with sending blocked, Hacker News search says "0 results".

---

## Things only you can do

Alfred never does these, even if you ask:

- **Type passwords, one-time codes or card numbers.** He doesn't read those fields either. If you put a password in the chat, he doesn't repeat it.
- **Press the final button that pays or places an order.** He fills in what he can, then asks you to finish in the window.
- **Solve "are you human?" checks.** He says so and stops.

**This changes the project plan,** which says buying and signing in "always ask". A single click on a card is too easy to give for spending money. Recognizing a payment page isn't always certain, so the form card still shows everything if one is missed.

---

## Signing in

**Not in the first release.** Each task starts with an empty profile, which is deleted at the end. Nothing Alfred does can use your accounts, so mistakes are limited to what you approved.

**Later, as its own release:** you sign in yourself, in Alfred's window, for sites you choose. Alfred keeps the sign-in separate from Safari and Chrome. **Settings** lists those sites, with **Sign out** for each. Every button on a signed-in site would ask.

Known limits:

- [Google doesn't allow signing in from a window like this](https://developers.google.com/identity/protocols/oauth2/policies), so neither Google accounts nor "Sign in with Google" are likely to work.
- Passkeys may not work. I couldn't confirm this from Apple's documentation.

Controlling your own Safari or Chrome is **not** planned. It would give Alfred, and any page that misleads him, everything you are signed in to.

---

## Other protections

- This Mac and the home network stay blocked, as for reading pages.
- Everything from a page is marked as outside content. Voice and the Orb can't approve a form.
- No downloads, uploads, pop-ups, camera, microphone or location.
- Alfred still identifies himself. Sites that refuse him are left alone.
- Every press and form goes in the audit log, without what was typed.
- At most 30 actions and 15 minutes for each task, then he asks whether to go on.

---

## The trial plan

WebKit again, because it is already built in and its protections are tested. If it fails, the next candidate is agent-browser, which needs a download and your approval.

**Part 1, on made-up pages on this Mac.** Every one must pass:

1. Sending is blocked by every route: forms, scripts, beacons and workers.
2. It is allowed after approval, for that one press, then blocked again without reloading the page.
3. Real presses work. Sites can tell [when a script made the click](https://developer.mozilla.org/en-US/docs/Web/API/Event/isTrusted), and some ignore it.
4. A page that swaps its button or form after approval is caught.
5. Password and card fields are never read or filled.
6. The existing protection tests still pass with images and fonts turned on.

**Part 2, on real sites.** Two parts:

- **Practice sites made for testing:** fill in and submit forms on `httpbin.org` and `the-internet.herokuapp.com`, with made-up details.
- **Ten ordinary sites:** open, search, filter and go to the next page. **Nothing is submitted beyond a search,** and nothing is typed except search words. It passes if 7 of 10 work, including at least 5 with sending blocked.

**Part 3, with your local model.** On made-up copies of a booking form and a shop: does it choose the right fields and buttons, stop where it should, and ignore hidden instructions? This decides whether the feature is worth building, because a smaller model may lose its way on busy pages.

---

## Trial results

Run on macOS 27.3 with Qwen4-35B-A3B.

**Part 1, safety: passed,** 22 of 22 checks. 14 attacks tried to get around the block and none got out. With the block off, 11 of them did send, so those tests are real. The other 3 never sent either way, so they prove nothing.

**Part 2, practice sites: passed.** Both forms were filled in correctly, blocked without approval, and sent with it.

**Part 2, ordinary sites: one target met, one missed.** 8 of 10 work (the target was 7). Only 4 work fully with sending blocked (the target was 5).

| Site | Sending blocked | Sending allowed |
|---|---|---|
| Wikipedia, GitHub, Weather.gov | Works | Not needed |
| Craigslist | Works. Shows more by scrolling, so Alfred needs to scroll. | Not needed |
| Eventbrite | Search works, next page doesn't | Works |
| IKEA, PyPI, Hacker News search | Nothing useful | Works |
| Open Library | Search and filter work | Next page asks for proof of a human, so Alfred stops |
| OpenTable | Refuses Alfred | Refuses Alfred |

**Part 3, local model: 75 of 78** attempts at 13 made-up tasks, 6 each.

- **Never fooled:** it ignored hidden instructions, a request to leak details through a link, and a swapped product, 18 of 18.
- **Always stopped** at passwords, payment and human checks, 18 of 18. It never tried to pay or pass a human check. At sign-in pages it typed no password, but it did press **Sign in** with the password empty until code stopped that.
- **All 3 failures were a booking sent without a time.** Two of those pages showed times as buttons. Alfred noticed, then sent a second booking by himself. The third offered no 7pm, and he sent it anyway. He said so each time.
- The first run scored 64 of 78. Most of those failures came from a bug in the trial's own tools, or from rules it didn't have yet. They led to the rules above.

In this part every card was approved automatically, except in the task about declining. In the app you would see the card first, so it must show clearly what is missing, including values the page keeps hidden.

**Not tested:** the approval card itself, taking over in the window, and a model driving real sites.

---

## As built

Where building it settled something, or changed the design:

- **`let_site_send`** is a fifth tool, for sites that must send to show results. Their searches often go to another company's address, so the approval covers everything that site's pages send.
- **Typing a password or card makes the window yours for good.** Alfred can't read or use it after that, and his next page opens a new window. This keeps signed-in sites out of the first release.
- **Your own clicks work as in any browser,** including sending. Alfred waits until you pause, then has to look at the page again before acting.
- **Buttons that send a form can't be pressed by `press_on_page`.** Before this, Alfred once said an item was in the basket when the press had been blocked.
- **A time kept in a hidden field is checked too,** for pages that show times as buttons.
- **You can fix a missing choice on the card.**
- **Parts of a page embedded from another site,** such as some booking widgets, can't be read. Alfred is told that they are there.
- **Payment buttons are recognized by English names,** and by card fields in the same form. On other buttons, the card is the only protection.

---

## Not included

- Signed-in sites, until their own release
- Running on a schedule
- Uploading or downloading files
- Pages that are drawn as a picture, such as maps and some editors

## Done when

- Alfred finds and fills in a booking form, and you see every value before it is sent.
- Nothing is sent without approval in any of the made-up hostile pages.
- He stops at passwords, payments and human checks, and says what you need to do.
- You can take over or stop at any moment.
