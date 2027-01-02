"""Using websites in a window the user can watch, and take over."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from alfred.tools import web
from alfred.tools.approvals import UNTRUSTED, ApprovalScope, typed_by_user
from alfred.tools.browser import CheckingProxy, Resolve
from alfred.tools.outgoing import HIDDEN_RE, InvalidEdit, MessageField, OutgoingMessage
from alfred.tools.registry import Preview, Tool, Turn, current_turn
from alfred.tools.safety import SafetyGuard, SafetyTier

logger = logging.getLogger(__name__)

MAX_ACTIONS = 30
MAX_TASK_SECONDS = 15 * 60
# The local model reads this in about a second.
MAX_PAGE_CHARS = 9_000
_MAX_FIELDS_CHARS = 5_000
_MAX_HIDDEN_SHOWN = 1_500
MAX_WINDOW_BYTES = 2_500_000_000
_START_SECONDS = 20.0
_STEP_SECONDS = 90.0
_WINDOW = Path(__file__).with_name("webkit_window.py")

_PAYS_RE = re.compile(
    r"\b(?:pay(?!ment (?:options|methods|plans))|paypal|place (?:my |your |the )?order|"
    r"order now|buy (?:it )?now|donate|"
    r"(?:complete|confirm|submit) (?:my |your |the )?(?:order|purchase|payment))\b",
    re.IGNORECASE,
)
_HUMAN_RE = re.compile(
    r"not a robot|(?:verify|verifying|confirm|prove|check)(?: that| if)? you(?:'re| are)(?: a| not a)? "
    r"(?:human|robot|bot)|complete the captcha|press (?:and|&) hold",
    re.IGNORECASE,
)
# Hidden values that are worth a warning when a page keeps them empty.
_CHOICE_NAME_RE = re.compile(r"date|time|slot|size|colou?r|seat|quantity|qty|guests|variant", re.I)
# These only watch visitors. Blocking them never changes what a page shows.
_TRACKERS = re.compile(
    r"(?:^|[.-])(?:google|doubleclick|facebook|gstatic|bing|clarity|hotjar|segment|sentry|datadog|newrelic|"
    r"nr-data|matomo|analytics|tiktok|pinterest|snapchat|amplitude|mixpanel|optimizely|criteo|"
    r"cookielaw|onetrust|quantum|adobedc|omtrdc|branch\.io|fullstory|taboola|linkedin|reddit)",
    re.IGNORECASE,
)

_STOPPED = {
    "theirs": "The user has typed something private in that window, so it is theirs now and you "
    "can't see or use it. Stop, and ask them to finish there. open_page starts a new window.",
    "busy": "The user is using the window right now. Stop, and let them finish.",
    "touched": "Nothing was sent. The user has used the window since you last looked. Look at the "
    "page again before doing anything else.",
    "changed": "Nothing was sent. The page changed after the user saw the form. Look at the page "
    "again.",
    "closed": "The user closed the window, which ends this task. Stop, and ask what they want.",
    "memory": "The page used too much memory, so the window was closed.",
    "idle": "The window was closed because it was not used for a while. Open the page again.",
    "unavailable": "This Mac can't open websites safely. It may need a newer macOS.",
    "failed": "The page could not be loaded.",
    "slow": "The site took too long to answer.",
}


class WebsiteError(Exception):
    """A step can't be done, for a reason the model can pass on."""


@dataclass
class _Window:
    """The process that shows one window, and what Alfred last saw in it."""

    process: asyncio.subprocess.Process
    proxy: CheckingProxy
    folder: tempfile.TemporaryDirectory[str]
    session_id: str | None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    replies: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    reader: asyncio.Task[None] | None = None
    closed: str = ""
    theirs: bool = False
    url: str = ""
    site: str = ""
    title: str = ""
    text: str = ""
    items: dict[int, dict[str, Any]] = field(default_factory=dict)
    shown: int = 0
    # The site whose scripts may send while Alfred looks around.
    open_site: str = ""
    # Forms already sent, so that a second one stands out.
    sent: set[tuple[str, str, str]] = field(default_factory=set)
    asked_unset: list[str] = field(default_factory=list)
    prepared: dict[str, Any] = field(default_factory=dict)


class Websites:
    """Keeps one window open for the chat that is using it."""

    def __init__(self, resolve: Resolve | None = None) -> None:
        self._resolve = resolve
        self._window: _Window | None = None
        # Windows that belong to the user now, until they close them.
        self._theirs: list[_Window] = []
        self._opening = asyncio.Lock()
        self._turn = Turn()
        self._actions = 0
        self._started = 0.0
        self._ended = ""
        self.on_change: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None

    # The window

    async def _start(self, session_id: str | None) -> _Window:
        proxy = CheckingProxy(self._resolve or web._resolve_public)
        port = await proxy.__aenter__()
        folder = tempfile.TemporaryDirectory(prefix="alfred-website-")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(_WINDOW), str(port), str(MAX_WINDOW_BYTES), folder.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            limit=2**25,
        )
        window = _Window(process, proxy, folder, session_id)
        window.reader = asyncio.create_task(self._listen(window))
        try:
            async with asyncio.timeout(_START_SECONDS):
                ready = await window.replies.get()
        except BaseException:
            await self._end(window)
            raise
        if ready.get("event") != "ready":
            await self._end(window)
            raise WebsiteError(_STOPPED["unavailable"])
        return window

    async def _listen(self, window: _Window) -> None:
        """Pass on answers, and note what the user does with the window."""
        assert window.process.stdout is not None
        with suppress(ValueError, asyncio.LimitOverrunError):
            async for line in window.process.stdout:
                message = json.loads(line)
                event = message.get("event")
                if event == "closed":
                    window.closed = str(message.get("why") or "closed")
                elif event == "theirs":
                    window.theirs = True
                    await self._tell()
                elif event == "user":
                    await self._tell()
                else:
                    window.replies.put_nowait(message)
        window.closed = window.closed or "failed"
        window.replies.put_nowait({"event": "closed"})
        if window is self._window or window in self._theirs:
            asyncio.get_running_loop().create_task(self._forget(window))

    async def _forget(self, window: _Window) -> None:
        if window is self._window:
            self._window = None
            if window.closed == "closed":
                self._ended = self._turn.id
        if window in self._theirs:
            self._theirs.remove(window)
        await self._end(window)
        await self._tell()

    async def _end(self, window: _Window) -> None:
        """Close a window and delete everything it kept."""
        window.closed = window.closed or "closed"
        if window.process.returncode is None:
            with suppress(ProcessLookupError):
                window.process.kill()
            await window.process.wait()
        if window.reader is not None and window.reader is not asyncio.current_task():
            window.reader.cancel()
            await asyncio.gather(window.reader, return_exceptions=True)
        await window.proxy.__aexit__(None, None, None)
        window.folder.cleanup()

    async def close(self) -> None:
        """Close every window, for the emergency stop and when Alfred quits."""
        self._ended = self._turn.id
        windows = [*self._theirs, *([self._window] if self._window else [])]
        self._window, self._theirs = None, []
        await asyncio.gather(*(self._end(window) for window in windows), return_exceptions=True)
        if windows:
            await self._tell()

    async def _tell(self) -> None:
        if self.on_change is not None:
            result = self.on_change(self.describe())
            if result is not None:
                await result

    def describe(self) -> dict[str, Any]:
        """Return what the HUD shows about the window."""
        window = self._window or (self._theirs[-1] if self._theirs else None)
        if window is None:
            return {"open": False, "site": "", "yours": False}
        return {"open": True, "site": window.site, "yours": window.theirs}

    async def show(self) -> bool:
        """Bring the window to the front."""
        window = self._window or (self._theirs[-1] if self._theirs else None)
        if window is None:
            return False
        await self._ask(window, {"do": "show"})
        return True

    async def _ask(self, window: _Window, job: dict[str, Any]) -> dict[str, Any]:
        """Have the window do one thing and return the answer."""
        async with window.lock:
            if window.closed:
                raise WebsiteError(_STOPPED.get(window.closed, _STOPPED["closed"]))
            assert window.process.stdin is not None
            try:
                window.process.stdin.write(json.dumps(job).encode() + b"\n")
                await window.process.stdin.drain()
                async with asyncio.timeout(_STEP_SECONDS):
                    answer = await window.replies.get()
            except OSError as exc:
                raise WebsiteError(_STOPPED["closed"]) from exc
            except BaseException as exc:
                # The answer would be taken for the next one's.
                window.closed = "failed"
                with suppress(ProcessLookupError):
                    window.process.kill()
                if isinstance(exc, TimeoutError):
                    raise WebsiteError("The page took too long, so the window was closed.") from exc
                raise
        if answer.get("event") == "closed":
            raise WebsiteError(_STOPPED.get(window.closed, _STOPPED["closed"]))
        return dict(answer["reply"])

    # Limits for one task

    def may_act(self) -> str | None:
        """Count a step, or return why Alfred has to stop for now."""
        turn = current_turn.get()
        if turn.id != self._turn.id or not self._started:
            self._ended = ""
            self._turn, self._actions, self._started = turn, 0, time.monotonic()
        if self._ended and self._ended == turn.id:
            return (
                "The user said no, or closed the window. Don't try again or look for another way. "
                "Say that nothing was sent, and ask what they want."
            )
        self._actions += 1
        if self._actions > MAX_ACTIONS or time.monotonic() - self._started > MAX_TASK_SECONDS:
            return "This is taking many steps. Stop, say how far you got, and ask whether to go on."
        return None

    def may_press(self, number: int) -> str | None:
        """Return why something can't be pressed, before the user is asked about it."""
        if reason := self.may_act():
            return reason
        try:
            item = self.item(self.current(), number)
        except WebsiteError as exc:
            return str(exc)
        if refusal := _only_theirs(item):
            asyncio.get_running_loop().create_task(self.show())
            return refusal
        if item["sends"]:
            return (
                f"Nothing was pressed or sent. \"{item['name']}\" sends a form, so use fill_in_form "
                f"with button {number} instead. It asks the user. If everything is filled in "
                "already, leave fields empty."
            )
        return None

    def may_open_up(self) -> str | None:
        """Return why the open site can't be let send."""
        if reason := self.may_act():
            return reason
        try:
            window = self.current()
        except WebsiteError as exc:
            return str(exc)
        if window.open_site == window.site:
            return f"{window.site} may already send. Something else is wrong with the page."
        return None

    def user_declined(self) -> None:
        """Stop asking until the user writes again."""
        self._ended = current_turn.get().id

    def current(self) -> _Window:
        """Return this chat's window."""
        window = self._window
        if window is None or window.closed:
            raise WebsiteError("No page is open. Use open_page first.")
        if window.session_id != current_turn.get().session_id:
            raise WebsiteError("The open page belongs to another chat. Use open_page first.")
        if window.theirs:
            raise WebsiteError(_STOPPED["theirs"])
        return window

    # Steps

    async def _step(self, window: _Window, job: dict[str, Any]) -> dict[str, Any]:
        answer = await self._ask(window, job)
        if problem := answer.get("error"):
            if problem == "theirs":
                window.theirs = True
            reason = answer.get("why", "")
            raise WebsiteError(
                _STOPPED.get(problem) or (f"Nothing was sent. {reason}" if reason else str(problem))
            )
        if "items" in answer:
            self._note(window, answer)
            await self._tell()
        return answer

    @staticmethod
    def _note(window: _Window, answer: dict[str, Any]) -> None:
        """Keep what the page shows now."""
        window.url, window.site, window.title = answer["url"], answer["site"], answer["title"]
        window.text = answer["text"]
        window.items = {int(number): item for number, item in answer["items"].items()}

    def _page(
        self, window: _Window, answer: dict[str, Any], note: str = "", *, start: int = 0
    ) -> dict[str, Any]:
        """Lay out the page for the model."""
        text = window.text
        part = text[start : start + MAX_PAGE_CHARS]
        window.shown = start + len(part)
        result: dict[str, Any] = {"result": note} if note else {}
        result |= {"address": window.url[:500], "title": window.title[:200], "page": part}
        if (left := len(text) - window.shown) > 0:
            result["cut"] = (
                f"{left} more characters follow. Use look_at_page with more or find to see them."
            )
            if fields := _fields_in(text[window.shown :]):
                result["fields_further_down"] = fields
        if answer.get("waiting"):
            result["problem"] = (
                "The site has not answered yet, so this is still the old page. Don't send anything "
                "again. Look at the page again in a moment."
            )
        elif answer.get("status", 0) >= 400:
            result["problem"] = f"The site answered with error {answer['status']}."
        stopped = [
            site
            for site in answer.get("stopped", [])
            if site == window.site or not _TRACKERS.search(site)
        ]
        if stopped:
            result["blocked"] = (
                f"The page tried to send something to {', '.join(stopped[:3])}, which was stopped. "
                "If it shows no results, an error or something missing, that is probably why, so "
                "don't report it as true. let_site_send asks the user to allow it."
            )
        if _HUMAN_RE.search(text[:20_000]):
            result["stop"] = (
                "This page wants proof that a person is there. Only the user can give it, in the "
                "window. Stop and tell them."
            )
        return result

    async def open(self, url: str) -> dict[str, Any]:
        """Open an address, in a new window if this chat has none."""
        try:
            address = web._parse_url(url)
            port = address.port or (443 if address.scheme == "https" else 80)
            await (self._resolve or web._resolve_public)(address.host, port)
        except (web.PageError, OSError) as exc:
            raise WebsiteError(str(exc)) from exc
        session_id = current_turn.get().session_id
        async with self._opening:
            window = self._window
            if window is not None and window.theirs:
                # It may hold a half-finished payment, so it stays open beside the new one.
                self._theirs.append(window)
                self._window = window = None
            if window is not None and (window.closed or window.session_id != session_id):
                self._window = None
                await self._end(window)
                window = None
            if window is None:
                try:
                    window = self._window = await self._start(session_id)
                except (OSError, TimeoutError) as exc:
                    raise WebsiteError("Alfred's browser window could not be opened.") from exc
        answer = await self._step(window, {"do": "open", "url": str(address)})
        if answer["status"] in (401, 403, 429, 451):
            raise WebsiteError(
                f"The site refuses Alfred (error {answer['status']}). Leave it, and tell the user."
            )
        return self._page(window, answer)

    async def look(self, find: str = "", more: bool = False) -> dict[str, Any]:
        """List the page again, or another part of it."""
        window = self.current()
        before, shown = window.text, window.shown
        answer = await self._step(window, {"do": "look"})
        if find:
            part = _around(window.text, find)
            if not part:
                return {"address": window.url[:500], "page": f"{find!r} is not on the page."}
            return {"address": window.url[:500], "page": part}
        if not more:
            return self._page(window, answer)
        if shown >= len(window.text):
            answer = await self._step(window, {"do": "look", "scroll": True})
            if len(window.text) <= shown:
                return {"result": "That was the end of the page. Nothing more appeared."}
        # Pages that drop what has scrolled past no longer start with the same text.
        start = shown if window.text[: min(shown, 2000)] == before[: min(shown, 2000)] else 0
        return self._page(window, answer, start=start)

    def item(self, window: _Window, number: int) -> dict[str, Any]:
        """Return what has this number on the page Alfred last saw."""
        if number not in window.items:
            raise WebsiteError(f"There is no [{number}] on the page. Look at the page again.")
        return window.items[number]

    async def press(self, number: int) -> dict[str, Any]:
        """Press one thing. Nothing is sent, unless the user lets this site send."""
        window = self.current()
        item, before = self.item(window, number), window.text
        answer = await self._step(window, {"do": "press", "id": number, "expected": _seen(item)})
        # Many sites keep trying to send statistics, so this matters only if nothing else happened.
        if window.site in answer["blocked"] and window.text == before:
            page = self._page(window, answer)
            return {
                "error": "This did not work. The button tried to send something to the site, which "
                "was stopped. Use fill_in_form with this button instead, which asks the user.",
                **page,
            }
        return self._page(window, answer, "Pressed.")

    async def let_site_send(self) -> dict[str, Any]:
        """Let the open site's scripts send, and load the page again."""
        window = self.current()
        site = window.site
        answer = await self._step(window, {"do": "allow", "site": site})
        window.open_site = site
        return self._page(window, answer, f"{site} may now send while you look around.")

    # Forms

    async def prepare(self, args: dict[str, Any], secret: Callable[[str], bool]) -> Preview | str:
        """Work out everything a form would send, for the user to read and change."""
        try:
            return await self._prepare(args, secret)
        except WebsiteError as exc:
            return str(exc)

    async def _prepare(self, args: dict[str, Any], secret: Callable[[str], bool]) -> Preview | str:
        window = self.current()
        entries: list[dict[str, Any]] = args.get("fields") or []
        button: int | None = args.get("button")
        numbers = [int(entry["number"]) for entry in entries]
        if len(set(numbers)) != len(numbers):
            return "Each field can be filled in only once."
        for number in numbers:
            item = self.item(window, number)
            if item["yours"]:
                return (
                    f"Only the user can fill in \"{item['name']}\". Leave it out, fill in the rest, "
                    "and tell them."
                )
            if refusal := _only_theirs(item):
                await self.show()
                return refusal
            if item["kind"] not in ("field", "choice", "checkbox", "radio"):
                return f"[{number}] is a {item['kind']}, not a field. Use press_on_page for it first."
        pressing = button is not None or bool(args.get("press_return"))
        if not entries and button is None:
            return "Give at least one field to fill in, or a button to press."
        if button is not None and (refusal := _only_theirs(self.item(window, button))):
            if not entries:
                await self.show()
                return refusal
        target = button if button is not None else numbers[-1]
        form = await self._step(window, {"do": "form", "id": target})
        known = {item["id"]: item for item in form["fields"]}

        filling: dict[int, str] = {}
        for entry in entries:
            number, value = int(entry["number"]), str(entry["value"])
            filling[number] = _fitting(known.get(number, {}), window.items[number], value)
        theirs = [item["name"] for item in form["fields"] if item["yours"]]
        pays = button is not None and bool(_only_theirs(window.items[button]))
        handing_over = bool(theirs) or pays
        if handing_over and not filling:
            await self.show()
            return (
                f"This form needs something only the user can enter: {', '.join(theirs)}. Stop, and "
                "ask them to finish it in the window."
            )
        unset = [
            item["name"]
            for item in form["fields"]
            if item["unset"] and not item["hidden"] and item["id"] not in filling
        ] + [
            # Where a page keeps what is chosen with its own buttons, such as a time.
            item["key"]
            for item in form["fields"]
            if item["hidden"] and not item["value"] and _CHOICE_NAME_RE.search(item["key"])
        ]
        if pressing and not handing_over and unset and unset != window.asked_unset:
            window.asked_unset = unset
            return (
                f"Nothing was sent. Nothing is chosen for: {', '.join(unset)}. Choose one, if "
                "needed by pressing it on the page. If what the user wants is not offered, stop and "
                "ask them."
            )

        fields, warnings = [], []
        # Kept apart from the rest by the site itself, so a page can't pass as another.
        fields.append(_line("site", "Site", form["page"][:300]))
        if form["to_site"] != form["site"]:
            warnings.append(f"This sends to {form['to_site']}, not to {form['site']}.")
        # Searching again is harmless.
        if (key := _form_key(form)) in window.sent and pressing and form["method"] != "GET":
            warnings.append("You already sent this form during this task. This would send it again.")
        for number, value in filling.items():
            fields.append(_form_field(number, known.get(number) or window.items[number], value))
        missing = []
        for item in form["fields"]:
            if item["id"] in filling or item["hidden"] or item["yours"]:
                continue
            if item["unset"] or item["value"] in ("", "off"):
                if (item["unset"] or item["required"]) and item["type"] not in ("radio", "file"):
                    # Shown so that the user can add it here.
                    missing.append(item["name"])
                    fields.append(_form_field(item["id"], item, item["value"], " (missing)"))
                continue
            fields.append(_form_field(item["id"], item, item["value"], " (already filled in)"))
        hidden = [item for item in form["fields"] if item["hidden"] and item["key"]]
        if hidden and pressing and not handing_over:
            lines = [f"{item['key']}: {item['value'][:120] or '(empty)'}" for item in hidden]
            fields.append(_line("hidden", "Also sent by the page", "\n".join(lines)[:_MAX_HIDDEN_SHOWN]))
        if pressing and not handing_over:
            if missing:
                warnings.append(f"Nothing is filled in for: {', '.join(missing)}.")
            if empty := [i["key"] for i in hidden if not i["value"] and _CHOICE_NAME_RE.search(i["key"])]:
                warnings.append(
                    f"The page has nothing chosen for: {', '.join(empty)}. Check that a time or "
                    "other choice isn't missing."
                )
        if handing_over:
            left = ", ".join(theirs) or "the last step"
            title, do = "Fill in this form?", "Fill in"
            warnings.append(f"Alfred stops after filling this in. You finish it in the window: {left}.")
        elif not pressing:
            title, do = "Fill in this form?", "Fill in"
            warnings.append("No button is pressed, but the page can see what is typed.")
        else:
            title, do = ("Fill in and send this form?" if filling else "Press this button?"), "Send"
            name = window.items[button]["name"] if button is not None else "Return"
            fields.append(_line("button", "Then press", name))
        everything = "\n".join(filling.values())
        if secret(everything):
            warnings.append("This seems to contain a password, key or card number.")
        if HIDDEN_RE.search(everything):
            warnings.append("This contains hidden characters, so it may not read the way it looks.")
        message = OutgoingMessage(
            kind="form",
            title=title,
            button=do,
            headline=f"{'Fill in a form' if filling else 'Press a button'} on {form['site']}",
            fields=fields,
            warnings=warnings,
        )
        window.prepared = {
            "form": form,
            "target": target,
            "press": ("button" if button is not None else "return") if pressing else "",
            "hand_over": handing_over,
            "theirs": theirs,
            "key": key,
            "asked_at": time.monotonic(),
        }

        def edit(edits: dict[str, str]) -> dict[str, Any]:
            editable = {item.key for item in message.fields if item.editable}
            changed = dict(filling)
            for name, value in edits.items():
                if name not in editable:
                    raise InvalidEdit(f"{name} can't be changed here.")
                number = int(name.removeprefix("field-"))
                try:
                    changed[number] = _fitting(known.get(number, {}), window.items[number], value)
                except WebsiteError as exc:
                    raise InvalidEdit(str(exc)) from exc
            return {**args, "fields": [{"number": n, "value": v} for n, v in changed.items()]}

        return Preview(message, edit)

    async def fill(self, args: dict[str, Any]) -> dict[str, Any]:
        """Do what the user approved, exactly as the card showed it."""
        window = self.current()
        plan, window.prepared = window.prepared, {}
        if "form" not in plan:
            raise WebsiteError(_STOPPED["changed"])
        # The time the user took to decide doesn't count towards the limit.
        self._started += time.monotonic() - plan["asked_at"]
        known = {item["id"]: item for item in plan["form"]["fields"]}
        fields = [
            {
                "id": int(entry["number"]),
                "value": _fitting(
                    known.get(int(entry["number"]), {}),
                    window.items[int(entry["number"])],
                    str(entry["value"]),
                ),
            }
            for entry in args.get("fields") or []
        ]
        answer = await self._ask(
            window,
            {
                "do": "fill",
                "target": plan["target"],
                "form": plan["form"],
                "fields": fields,
                "press": "" if plan["hand_over"] else plan["press"],
            },
        )
        if answer.get("error") == "field":
            name = window.items.get(answer["id"], {}).get("name", answer["id"])
            raise WebsiteError(f"Nothing was sent. \"{name}\" {answer['why']}.")
        if answer.get("error") == "press":
            raise WebsiteError(f"The fields are filled in, but nothing was sent. {answer['why']}")
        if problem := answer.get("error"):
            raise WebsiteError(_STOPPED.get(problem, f"Nothing was sent. {problem}"))
        went_elsewhere = answer["url"] != window.url
        self._note(window, answer)
        window.asked_unset = []
        await self._tell()
        if plan["hand_over"]:
            await self.show()
            left = ", ".join(plan["theirs"]) or "pressing the last button"
            return self._page(
                window,
                answer,
                "The fields are filled in, but nothing was sent. The rest is for the user, in the "
                f"window, which is now in front: {left}. Stop and tell them.",
            )
        if not answer["pressed"]:
            return self._page(window, answer, "Filled in. Nothing was pressed.")
        if answer["moved"] or answer["sent"] or went_elsewhere:
            window.sent.add(plan["key"])
            note = (
                "Filled in and sent. Check the page for what the site says before telling the user "
                "that it worked."
            )
        elif answer["wrong"]:
            note = f"Nothing was sent. The page says: {'; '.join(answer['wrong'])}"
        else:
            note = (
                "The button was pressed, but nothing seems to have been sent. Check the page for a "
                "message, or a field that is missing or wrong."
            )
        return self._page(window, answer, note)


def _seen(item: dict[str, Any]) -> dict[str, Any]:
    return {"kind": item["kind"], "name": item["name"]}


def _only_theirs(item: dict[str, Any]) -> str | None:
    """Return why only the user may press this, if so."""
    if item["kind"] != "link" and _PAYS_RE.search(item["name"]):
        return (
            f"\"{item['name']}\" pays or places an order. Only the user can press it, in the window, "
            "which is now in front. Stop and tell them what is left to do."
        )
    if _HUMAN_RE.search(item["name"]):
        return (
            "Only the user can prove that a person is there, in the window, which is now in front. "
            "Stop and tell them."
        )
    return None


def _form_key(form: dict[str, Any]) -> tuple[str, str, str]:
    page = urlsplit(form["to"] or form["page"])
    return form["to_site"], page.path, form["button"]["name"]


def _is_card_number(text: str) -> bool:
    digits = re.sub(r"[ -]", "", text)
    if not re.fullmatch(r"\d{13,19}", digits):
        return False
    total = 0
    for index, digit in enumerate(reversed(digits)):
        value = int(digit) * (1 + index % 2)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _fitting(known: dict[str, Any], item: dict[str, Any], value: str) -> str:
    """Return the value as the field takes it, or raise if it can't be used."""
    name = item["name"]
    if item["kind"] in ("checkbox", "radio"):
        if (given := value.strip().lower()) in ("on", "true", "yes", "checked", "ticked"):
            return "on"
        if given in ("off", "false", "no", "unchecked", "unticked"):
            return "off"
        raise WebsiteError(f'"{name}" takes only on or off.')
    if _is_card_number(value):
        raise WebsiteError("That looks like a card number. Only the user can type one, in the window.")
    if choices := known.get("choices"):
        match = [choice for choice in choices if choice.casefold() == value.strip().casefold()]
        if not match:
            offered = ", ".join(choices[:40])
            raise WebsiteError(f'"{name}" does not offer "{value[:80]}". It offers: {offered}.')
        return str(match[0])
    shapes = {"date": r"\d{4}-\d{2}-\d{2}", "time": r"\d{2}:\d{2}", "month": r"\d{4}-\d{2}"}
    shape = shapes.get(known.get("type", ""))
    if value and shape and not re.fullmatch(shape, value.strip()):
        example = {"date": "2027-01-31", "time": "19:30", "month": "2027-01"}[known["type"]]
        raise WebsiteError(f'"{name}" takes a value like {example}.')
    return value.strip() if shape else value


def _line(key: str, label: str, value: str) -> MessageField:
    return MessageField(key=key, label=label, kind="other", value=value, editable=False)


def _form_field(number: int, item: dict[str, Any], value: str, note: str = "") -> MessageField:
    kind = item.get("type") or item.get("kind")
    options = ["on", "off"] if kind == "checkbox" else list(item.get("choices", []))
    label = f"{item['name']}{note}"
    return MessageField(
        key=f"field-{number}",
        label=label,
        kind="text" if kind == "textarea" else "line",
        value=value,
        # Turning one of these off would need another turned on.
        editable=kind != "radio",
        options=options,
    )


def _fields_in(text: str) -> str:
    """Return the part of a page with its fields, which a long page would otherwise cut off."""
    lines = text.split("\n")
    at = [i for i, line in enumerate(lines) if re.match(r"\[\d+\] (?:field|choice|checkbox|radio) ", line)]
    return "\n".join(lines[max(0, at[0] - 3) : at[-1] + 4])[:_MAX_FIELDS_CHARS] if at else ""


def _around(text: str, find: str) -> str:
    """Return the lines around each place where some text appears."""
    lines, wanted = text.split("\n"), find.casefold()
    keep: set[int] = set()
    for index, line in enumerate(lines):
        if wanted in line.casefold():
            keep.update(range(max(0, index - 3), min(len(lines), index + 20)))
    return "\n".join(lines[index] for index in sorted(keep))[:MAX_PAGE_CHARS]


_NUMBER = {"type": "integer", "description": "The number in [brackets] from the latest view of the page."}


class WebsiteToolProvider:
    """Provides the tools for using websites."""

    def __init__(self, websites: Websites, guard: SafetyGuard) -> None:
        self.websites = websites
        self.guard = guard

    def get_tools(self) -> list[Tool]:
        common: dict[str, Any] = {
            "data_labels": frozenset({UNTRUSTED}),
            # The page will have changed by the next turn.
            "keep_result": False,
            "live_view": True,
            "pre_check": lambda _args: self.websites.may_act(),
        }
        return [
            Tool(
                name="open_page",
                description=(
                    "Start using a website for the user, such as to fill in a booking or order "
                    "form, or to choose and compare things on it. Returns the page's text, with a "
                    "number like [12] on each link, button and field. The user doesn't see it, so "
                    "never use it to show them something in their browser. To only read a page, "
                    "use read_page. To search the web, use web_search."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "Address starting with http:// or https://.",
                        }
                    },
                    "required": ["url"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=lambda args: self._run(self.websites.open(args["url"])),
                sends_out=lambda args, text: not typed_by_user(str(args.get("url", "")), text),
                summary_builder=lambda args: f"Open {args.get('url', '')} in Alfred's browser",
                **common,
            ),
            Tool(
                name="look_at_page",
                description=(
                    "See the page open in Alfred's browser window again, for example after the "
                    "user has done something in it, or another part of a long page."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "find": {
                            "type": "string",
                            "description": "Only show the parts around this text.",
                        },
                        "more": {
                            "type": "boolean",
                            "description": (
                                "Show what follows the part last shown, scrolling down for more "
                                "results if needed."
                            ),
                        },
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=lambda args: self._run(
                    self.websites.look(str(args.get("find") or ""), bool(args.get("more")))
                ),
                summary_builder=lambda _args: "Look at the open page",
                **common,
            ),
            Tool(
                name="press_on_page",
                description=(
                    "Press a numbered link, button, tab or option on the page open in Alfred's "
                    "browser window, and return the page afterwards. It can't send a form."
                ),
                parameters={
                    "type": "object",
                    "properties": {"number": _NUMBER},
                    "required": ["number"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda args: self._run(self.websites.press(args["number"])),
                approval_scope=self._press_scope,
                approval_note=self._press_note,
                on_denied=self.websites.user_declined,
                summary_builder=self._press_summary,
                **{**common, "pre_check": lambda args: self.websites.may_press(args["number"])},
            ),
            Tool(
                name="fill_in_form",
                description=(
                    "Fill in fields on the page open in Alfred's browser window, then press one "
                    "button, all in one step. The user is shown everything and decides, so don't "
                    "ask them first. Use only details the user gave: if a needed one is missing, "
                    "ask for it instead. Passwords, codes and card details are for the user to "
                    "type. Turn off extras they didn't ask for, such as offers or insurance."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "fields": {
                            "type": "array",
                            "description": "May be empty, to only press the button.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "number": _NUMBER,
                                    "value": {
                                        "type": "string",
                                        "description": (
                                            "Text, the exact choice, a date as 2027-01-31, or on "
                                            "or off for a checkbox."
                                        ),
                                    },
                                },
                                "required": ["number", "value"],
                            },
                        },
                        "button": {
                            **_NUMBER,
                            "description": "The number of the button to press afterwards.",
                        },
                        "press_return": {
                            "type": "boolean",
                            "description": (
                                "Press Return in the last field instead, for a search box without "
                                "a button."
                            ),
                        },
                    },
                    "required": ["fields"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda args: self._run(self.websites.fill(args)),
                preview=lambda args: self.websites.prepare(
                    args, lambda text: self.guard.redact_text(text) != text
                ),
                on_denied=self.websites.user_declined,
                # What is typed stays out of the log.
                log_args=lambda args: {
                    "fields": [
                        entry.get("number") if isinstance(entry, dict) else None
                        for entry in args.get("fields") or []
                    ],
                    "button": args.get("button"),
                },
                summary_builder=lambda _args: f"Fill in a form on {self._site()}",
                **common,
            ),
            Tool(
                name="let_site_send",
                description=(
                    "Ask the user to let the site open in Alfred's browser window send information "
                    "while you look around, and load the page again. Only for a page that can't "
                    "show its content or results without it."
                ),
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda _args: self._run(self.websites.let_site_send()),
                on_denied=self.websites.user_declined,
                approval_note=(
                    "Its pages can then send information to any site they use, as in any browser. "
                    "Forms still ask, and so does every button."
                ),
                summary_builder=lambda _args: f"Let {self._site()} send while Alfred looks around",
                **{**common, "pre_check": lambda _args: self.websites.may_open_up()},
            ),
        ]

    async def _run(self, step: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await step
        except WebsiteError as exc:
            return {"error": str(exc)}

    def _site(self) -> str:
        try:
            return self.websites.current().site or "this page"
        except WebsiteError:
            return "a website"

    def _press_scope(self, _args: dict[str, Any]) -> ApprovalScope | None:
        window = self.websites.current()
        if not window.site or window.open_site == window.site:
            return None  # Its buttons can send, so each one asks.
        return ApprovalScope(
            "website",
            window.site,
            f"press links and buttons on {window.site}, with sending blocked",
            chat_only=True,
        )

    def _press_note(self, _args: dict[str, Any]) -> str:
        try:
            window = self.websites.current()
        except WebsiteError:
            return ""
        return f"{window.site} may send, so this button could do something." if (
            window.open_site == window.site
        ) else ""

    def _press_summary(self, args: dict[str, Any]) -> str:
        window = self.websites.current()
        item = window.items.get(int(args["number"]))
        return f"Press \"{item['name'] if item else args['number']}\" on {window.site}"
