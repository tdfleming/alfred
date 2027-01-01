# Phase C, step 4: Website actions

**Status:** proposed. Nothing is built, and a trial comes first.

## Goal

"Find a table for four on Friday, and fill in the booking." Alfred works through a website in a window you can watch. He shows you exactly what he is about to send, and sends nothing until you approve it.

---

## The main risk

A web page can contain text written to mislead Alfred, and buttons can do anything, whatever they are labelled. So safety can't depend on the model judging a page correctly, or on a button's name.

Instead, **WebKit blocks sending until you approve it.** Reading a page mostly uses one kind of request (`GET`). Submitting a form, placing an order or deleting something normally uses others (`POST`, `PUT`, `PATCH`, `DELETE`). WebKit can block by kind: on macOS 27.3, it accepts a rule with `request-method`. It has not been tried on real pages.

This isn't complete protection:

- Some sites use `POST` just to show results, so they would break until approved.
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

After approval, Alfred checks that the page, fields and button are still the same. If not, he stops. Sending is then allowed for that one press, and blocked again once the page settles.

**If pressing something needs to send,** the block stops it. Alfred says so and asks, rather than trying another way.

---

## Things only you can do

Alfred never does these, even if you ask:

- **Type passwords, one-time codes or card numbers.** He doesn't read those fields either.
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

## Trial first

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
