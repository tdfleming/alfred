"""Alfred's own browser window, driven by JSON lines on stdin.

Run as a script in a separate process: `webkit_window.py PROXY_PORT MAX_BYTES FOLDER`. Each line in
gets one line back with a `reply`. Lines with an `event` say what the user did. Closing stdin closes
the window. If any protection can't be set up, no page is loaded.
"""

from __future__ import annotations

import ctypes
import json
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Run with -I, so this folder isn't on the path. Added last, so nothing in it can replace a module.
sys.path.append(str(Path(__file__).parent))

import AppKit  # noqa: E402
import objc  # noqa: E402
import WebKit  # noqa: E402
import webkit_reader as reader  # noqa: E402
from Foundation import NSURL, NSBundle, NSDate, NSDefaultRunLoopMode, NSURLRequest  # noqa: E402

MAX_TEXT_CHARS = 400_000
IDLE_SECONDS = 30 * 60
# Alfred waits this long after the user's last click or key before doing anything.
USER_PAUSE_SECONDS = 3.0
USER_WAIT_SECONDS = 15.0
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
_SCHEMES = frozenset({"http", "https", "about", "blob", "data"})
# Allow, but never hand the address to another app that claims it.
_ALLOW_HERE = 3
_USER_EVENTS = (
    AppKit.NSEventTypeLeftMouseDown,
    AppKit.NSEventTypeRightMouseDown,
    AppKit.NSEventTypeOtherMouseDown,
    AppKit.NSEventTypeKeyDown,
)

_text = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_text.CFStringCreateWithCString.restype = ctypes.c_void_p
_text.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
_text.CFRelease.argtypes = [ctypes.c_void_p]
_network = ctypes.CDLL("/System/Library/Frameworks/CFNetwork.framework/CFNetwork")


def _is_shared_ending(host: str) -> bool:
    """Return whether anyone can register names under this, as with "co.uk" or "github.io"."""
    check = _network._CFHostIsDomainTopLevel
    check.restype, check.argtypes = ctypes.c_bool, [ctypes.c_void_p]
    name = _text.CFStringCreateWithCString(None, host.encode(), 0x08000100)
    try:
        return bool(check(name))
    finally:
        _text.CFRelease(name)


def site_of(url: str) -> str:
    """Return the part of an address that belongs to one owner, such as "ikea.com"."""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return ""
    if not re.fullmatch(r"[a-z0-9.-]+", host) or re.fullmatch(r"[0-9.]+", host):
        return host
    parts = host.split(".")
    for index in range(len(parts) - 1):
        try:
            if _is_shared_ending(".".join(parts[index + 1 :])):
                return ".".join(parts[index:])
        except AttributeError:
            break  # macOS no longer offers this, so only the exact name matches.
    return host


def say(message: dict[str, Any]) -> None:
    print(json.dumps(message), flush=True)


class WindowWatcher(reader.Watcher):
    """Decides what may leave the page, and hears what the user does."""

    window: Any = None

    def userContentController_didReceiveScriptMessage_replyHandler_(
        self, _controller: Any, message: Any, reply: Any
    ) -> None:
        body = message.body()
        allowed = self.window.may_send(str(body["method"]), str(body["url"]), script=True,
                                       quiet=bool(body["quiet"]))
        reply(allowed, None)

    def userContentController_didReceiveScriptMessage_(self, _controller: Any, _message: Any) -> None:
        self.window.hand_over()

    def webView_decidePolicyForNavigationAction_decisionHandler_(
        self, _view: Any, action: Any, decide: Any
    ) -> None:
        request = action.request()
        url = str(request.URL().absoluteString())
        allowed = urlsplit(url).scheme in _SCHEMES and self.window.may_send(
            str(request.HTTPMethod()), url
        )
        frame = action.targetFrame()
        if allowed and (frame is None or frame.isMainFrame()):
            self.window.moved += 1
            self.window.stopped.clear()
        decide(_ALLOW_HERE if allowed else WebKit.WKNavigationActionPolicyCancel)

    def webView_decidePolicyForNavigationResponse_decisionHandler_(
        self, _view: Any, answer: Any, decide: Any
    ) -> None:
        response = answer.response()
        if answer.isForMainFrame() and response.respondsToSelector_("statusCode"):
            self.window.status = int(response.statusCode())
        # Anything that can't be shown would be a download.
        decide(
            WebKit.WKNavigationResponsePolicyAllow
            if answer.canShowMIMEType()
            else WebKit.WKNavigationResponsePolicyCancel
        )

    def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(
        self, view: Any, _configuration: Any, action: Any, _features: Any
    ) -> None:
        # A link that wants a new window opens in this one.
        request = action.request()
        if str(request.HTTPMethod()) == "GET" and urlsplit(
            str(request.URL().absoluteString())
        ).scheme in ("http", "https"):
            view.loadRequest_(NSURLRequest.requestWithURL_(request.URL()))
        return None

    def webView_requestMediaCapturePermissionForOrigin_initiatedByFrame_type_decisionHandler_(
        self, _view: Any, _origin: Any, _frame: Any, _type: Any, decide: Any
    ) -> None:
        decide(WebKit.WKPermissionDecisionDeny)

    def webView_didStartProvisionalNavigation_(self, _view: Any, _navigation: Any) -> None:
        self.window.waiting = True

    def webView_didCommitNavigation_(self, _view: Any, _navigation: Any) -> None:
        self.window.waiting = False
        self.window.arrived = True

    def webView_didFailNavigation_withError_(self, _view: Any, _navigation: Any, error: Any) -> None:
        self._failed(error)

    def webView_didFailProvisionalNavigation_withError_(
        self, _view: Any, _navigation: Any, error: Any
    ) -> None:
        self._failed(error)

    @objc.python_method
    def _failed(self, error: Any) -> None:
        # Replaced by another page, which is now on its way instead.
        if error.code() == -999:
            return
        self.window.waiting = False
        # Stopped by the checks here, so the site didn't fail.
        if error.code() != 102:
            self.problem = self.problem or "failed"

    def windowWillClose_(self, _notice: Any) -> None:
        say({"event": "closed"})
        sys.exit(0)


def _edit_menu() -> Any:
    """Copy, paste and closing only work in a window if a menu offers them."""
    bar = AppKit.NSMenu.alloc().init()
    for title, entries in (
        ("Alfred", ()),
        ("File", (("Close", "performClose:", "w"),)),
        (
            "Edit",
            (
                ("Undo", "undo:", "z"),
                ("Cut", "cut:", "x"),
                ("Copy", "copy:", "c"),
                ("Paste", "paste:", "v"),
                ("Select All", "selectAll:", "a"),
            ),
        ),
    ):
        menu = AppKit.NSMenu.alloc().initWithTitle_(title)
        for name, action, key in entries:
            menu.addItemWithTitle_action_keyEquivalent_(name, action, key)
        item = AppKit.NSMenuItem.alloc().init()
        item.setSubmenu_(menu)
        bar.addItem_(item)
    return bar


class Window:
    """One page in a visible window, with an empty profile and every protection on."""

    def __init__(self, port: int, max_bytes: int, folder: str) -> None:
        self.max_bytes = max_bytes
        # Sites that may be sent to until the approved press is over.
        self.approved: frozenset[str] = frozenset()
        # The site whose scripts may send while Alfred looks around.
        self.open_site = ""
        # Whether the user is the one using the page, so that it works as in any browser.
        self.hands_on = False
        self.theirs = False
        self.touched = False
        self.user_at = 0.0
        self.used_at = time.monotonic()
        self.status = 0
        self.moved = 0
        # Whether another page was asked for and hasn't arrived, so the old one is still showing.
        self.waiting = False
        self.arrived = False
        self.sent: list[str] = []
        self.blocked: list[str] = []
        # Everything this page was stopped from sending, which may be why something is missing.
        self.stopped: set[str] = set()

        store = WebKit.WKWebsiteDataStore.nonPersistentDataStore()
        configuration = WebKit.WKWebViewConfiguration.alloc().init()
        preferences = configuration.preferences()
        controller = configuration.userContentController()
        if not (
            store.respondsToSelector_("setProxyConfigurations:")  # macOS 14
            and preferences.respondsToSelector_("_setPeerConnectionEnabled:")
            and WebKit.WKWebView.instancesRespondToSelector_("_webProcessIdentifier")
            and controller.respondsToSelector_(
                "addScriptMessageHandlerWithReply:contentWorld:name:"
            )
        ):
            raise reader.Stop("unavailable")
        store.setProxyConfigurations_([reader.proxy_settings(port)])
        configuration.setWebsiteDataStore_(store)
        configuration.setMediaTypesRequiringUserActionForPlayback_(
            WebKit.WKAudiovisualMediaTypeAll
        )
        # WebRTC connects without using the proxy.
        preferences._setPeerConnectionEnabled_(False)
        preferences.setJavaScriptCanOpenWindowsAutomatically_(False)
        controller.addContentRuleList_(
            reader.compile_rules(
                folder,
                [
                    *(reader.block({"url-filter": item}) for item in reader.LOCAL_ADDRESSES),
                    reader.block({"url-filter": ".*", "resource-type": ["websocket", "ping"]}),
                ],
            )
        )

        self.watcher = WindowWatcher.alloc().init()
        self.watcher.window = self
        self.world = WebKit.WKContentWorld.worldWithName_("alfred")
        controller.addScriptMessageHandlerWithReply_contentWorld_name_(
            self.watcher, WebKit.WKContentWorld.pageWorld(), "gate"
        )
        controller.addScriptMessageHandler_contentWorld_name_(self.watcher, self.world, "secret")
        for name, world in (
            ("website_gate.js", WebKit.WKContentWorld.pageWorld()),
            ("website_page.js", self.world),
        ):
            source = Path(__file__).with_name(name).read_text()
            script = WebKit.WKUserScript.alloc()
            controller.addUserScript_(
                script.initWithSource_injectionTime_forMainFrameOnly_inContentWorld_(
                    source, WebKit.WKUserScriptInjectionTimeAtDocumentStart, False, world
                )
            )

        frame = ((0, 0), (1100, 820))
        self.view = WebKit.WKWebView.alloc().initWithFrame_configuration_(frame, configuration)
        self.view.setCustomUserAgent_(reader.USER_AGENT)
        self.view.setAllowsBackForwardNavigationGestures_(True)
        if self.view.respondsToSelector_("_setWindowOcclusionDetectionEnabled:"):
            # Otherwise a page behind other windows is told it can't be seen, and may stay empty.
            self.view._setWindowOcclusionDetectionEnabled_(False)
        self.view.setNavigationDelegate_(self.watcher)
        self.view.setUIDelegate_(self.watcher)

        self.window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskMiniaturizable
            | AppKit.NSWindowStyleMaskResizable,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setContentView_(self.view)
        self.window.setDelegate_(self.watcher)
        self.window.center()
        self.show_address()
        # Behind everything else, so that it never interrupts the user.
        self.window.orderBack_(None)

    # What may leave the page

    def may_send(self, method: str, url: str, *, script: bool = False, quiet: bool = False) -> bool:
        """Return whether a request may go out, and note it if it does more than read."""
        if method.upper() in _READS:
            return True
        site = site_of(url)
        allowed = (
            self.hands_on
            or site in self.approved
            or (script and bool(self.open_site) and self.open_site == self.site())
        )
        if not quiet:
            (self.sent if allowed else self.blocked).append(site)
            if not allowed:
                self.stopped.add(site)
        return allowed

    def url(self) -> str:
        return str(self.view.URL().absoluteString()) if self.view.URL() else ""

    def site(self) -> str:
        return site_of(self.url())

    # Sharing the window with the user

    def hand_over(self) -> None:
        """Leave the window to the user for good, once they type something private into it."""
        if not self.theirs:
            self.theirs = self.hands_on = True
            self.show_address()
            say({"event": "theirs"})

    def notice(self, event: Any) -> None:
        """Note when the user clicks or types in the page. Alfred's own presses don't pass here."""
        if event.type() not in _USER_EVENTS or event.window() != self.window:
            return
        if event.type() != AppKit.NSEventTypeKeyDown:
            inside = AppKit.NSPointInRect(
                event.locationInWindow(), self.window.contentView().frame()
            )
            if not inside:
                return  # The title bar.
        elif event.modifierFlags() & AppKit.NSEventModifierFlagCommand:
            return  # Such as closing the window.
        self.user_at = self.used_at = time.monotonic()
        if not self.hands_on:
            say({"event": "user"})
        self.hands_on = self.touched = True

    def spin(self, seconds: float) -> None:
        """Let the window and page work for a while."""
        app = AppKit.NSApplication.sharedApplication()
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                AppKit.NSEventMaskAny,
                NSDate.dateWithTimeIntervalSinceNow_(min(left, 0.05)),
                NSDefaultRunLoopMode,
                True,
            )
            if event is not None:
                self.notice(event)
                app.sendEvent_(event)

    def check(self) -> None:
        """Close the window if it was forgotten, or if its page uses too much memory."""
        pid = self.view._webProcessIdentifier()
        if pid and reader.memory_used(pid) > self.max_bytes:
            say({"event": "closed", "why": "memory"})
            sys.exit(0)
        if time.monotonic() - self.used_at > IDLE_SECONDS:
            say({"event": "closed", "why": "idle"})
            sys.exit(0)

    def show_address(self) -> None:
        """Show the real address, since the user may be about to type a password here."""
        parts = urlsplit(self.url())
        host = parts.hostname or "Alfred's browser"
        self.window.setTitle_(f"Not secure: {host}" if parts.scheme == "http" else host)
        self.window.setSubtitle_(
            "Yours. Alfred no longer uses this window."
            if self.theirs
            else "Alfred is using this window. Click in the page to take over."
        )

    def take_turn(self, *, acting: bool) -> str | None:
        """Start one of Alfred's steps, or say why he has to leave the window alone."""
        end = time.monotonic() + USER_WAIT_SECONDS
        while not self.theirs and time.monotonic() - self.user_at < USER_PAUSE_SECONDS:
            if time.monotonic() > end:
                return "busy"
            self.spin(0.2)
        if self.theirs:
            return "theirs"
        if acting and self.touched:
            return "touched"
        self.hands_on = False
        self.sent, self.blocked, self.moved = [], [], 0
        return None

    # Using the page

    def ask(self, name: str, *args: Any, seconds: float = 10.0) -> Any:
        """Call one of Alfred's functions in the page, out of the page's reach."""
        box: list[Any] = []
        self.view.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            f"return JSON.stringify(alfredPage.{name}(...args) ?? null)",
            {"args": list(args)},
            None,
            self.world,
            lambda answer, _error: box.append(answer),
        )
        end = time.monotonic() + seconds
        while not box:
            if time.monotonic() > end:
                return {"error": "The page is not responding."}
            self.spin(0.02)
        return json.loads(box[0]) if box[0] else {"error": "The page is not responding."}

    def settle(self, seconds: float, quiet: float = 1.0) -> None:
        """Wait until the page has stopped changing."""
        start = since = time.monotonic()
        before = None
        while (now := time.monotonic()) - start < seconds:
            self.spin(0.15)
            size = self.ask("size", seconds=3.0)
            if size != before or self.waiting:
                before, since = size, now
            still = time.monotonic() - since
            if (still > quiet and not self.view.isLoading()) or still > 3 * quiet:
                break
        self.show_address()

    def press(self, item: int, expected: Any = None) -> str | None:
        """Press something with a real mouse event, which pages can't tell from the user's."""
        spot = self.ask("aim", item, expected)
        if "error" in spot:
            return str(spot["error"])
        place = (spot["x"], self.view.bounds().size.height - spot["y"])
        for kind, pressure in (
            (AppKit.NSEventTypeLeftMouseDown, 1),
            (AppKit.NSEventTypeLeftMouseUp, 0),
        ):
            event = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                kind, place, 0, AppKit.NSProcessInfo.processInfo().systemUptime(),
                self.window.windowNumber(), None, 0, 1, pressure,
            )
            if kind == AppKit.NSEventTypeLeftMouseDown:
                self.view.mouseDown_(event)
            else:
                self.view.mouseUp_(event)
            self.spin(0.06)
        return None

    def press_return(self, item: int) -> None:
        """Press Return in a field."""
        self.ask("focus", item)
        self.window.makeFirstResponder_(self.view)
        for kind in (AppKit.NSEventTypeKeyDown, AppKit.NSEventTypeKeyUp):
            event = AppKit.NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
                kind, (0, 0), 0, AppKit.NSProcessInfo.processInfo().systemUptime(),
                self.window.windowNumber(), None, "\r", "\r", False, 36,
            )
            if kind == AppKit.NSEventTypeKeyDown:
                self.view.keyDown_(event)
            else:
                self.view.keyUp_(event)
            self.spin(0.05)

    def result(self, **extra: Any) -> dict[str, Any]:
        """Describe the page as it is now, and what it sent or tried to send."""
        page = self.ask("look", MAX_TEXT_CHARS)
        self.touched = False
        return {
            **page,
            "site": site_of(str(page.get("url", ""))),
            "status": self.status,
            "sent": sorted(set(self.sent)),
            "blocked": sorted(set(self.blocked)),
            "stopped": sorted(self.stopped),
            "moved": self.moved > 0,
            "waiting": self.waiting,
            **extra,
        }

    def load(self, url: str) -> dict[str, Any]:
        self.status = 0
        self.watcher.problem = ""
        self.view.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        self.waiting, self.arrived = True, False
        self.settle(25.0)
        if self.waiting:
            self.view.stopLoading_(None)
            return {"error": "slow"}
        # Without a new page, what is showing is still the old one.
        if self.watcher.problem or not self.arrived:
            return {"error": "failed"}
        return self.result()

    def form(self, item: int) -> dict[str, Any]:
        found = self.ask("form", item)
        if "error" not in found:
            found["site"] = site_of(found["page"])
            found["to_site"] = site_of(found["to"]) if found["to"] else found["site"]
        return found

    def fill_in(self, job: dict[str, Any]) -> dict[str, Any]:
        """Fill in what the user approved, then press, if the page is still what they saw."""
        target, before = job["target"], job["form"]
        if self.form(target) != before:
            return {"error": "changed"}
        theirs = {item["id"]: item for item in before["fields"]}
        for entry in job["fields"]:
            if self.touched:
                return {"error": "touched"}
            item, value = entry["id"], entry["value"]
            kind = theirs[item]["type"] if item in theirs else ""
            if kind in ("checkbox", "radio"):
                now = next(
                    (f["value"] for f in self.form(target)["fields"] if f["id"] == item), None
                )
                problem = self.press(item) if now != value else None
                if problem:
                    return {"error": "field", "id": item, "why": problem}
            else:
                done = self.ask("fill", item, value)
                if "error" in done:
                    return {"error": "field", "id": item, "why": done["error"]}
                # A page may tidy up what is typed, such as adding spaces to a phone number.
                if _bare(done["now"]) != _bare(value):
                    return {"error": "field", "id": item, "why": "did not accept that value"}
            self.spin(0.1)
        if not job["press"]:
            self.settle(4.0)
            return self.result(pressed=False)

        filled = {entry["id"] for entry in job["fields"]}
        after = self.form(target)
        if "error" in after or any(
            after[key] != before[key] for key in ("page", "button", "method", "to")
        ):
            return {"error": "changed"}
        for field in after["fields"]:
            if field["hidden"] or field["id"] in filled:
                continue
            known = theirs.get(field["id"])
            # Something the user didn't see must not be sent with the rest.
            if field["value"] not in ("", "off") if known is None else field["value"] != known["value"]:
                if not (field["type"] == "radio" and field["value"] == "off"):
                    return {"error": "changed"}
        if self.touched:
            return {"error": "touched"}
        self.approved = frozenset({before["site"], before["to_site"]} - {""})
        try:
            if job["press"] == "return":
                self.press_return(target)
            elif problem := self.press(target, before["button"]):
                return {"error": "press", "why": problem}
            # A booking can take a while to answer.
            self.settle(40.0, quiet=2.0)
        finally:
            self.approved = frozenset()
        wrong = [] if self.moved else self.ask("wrong", target)
        return self.result(pressed=True, wrong=wrong if isinstance(wrong, list) else [])

    def do(self, job: dict[str, Any]) -> dict[str, Any]:
        """Carry out one of Alfred's steps."""
        self.used_at = time.monotonic()
        action = job["do"]
        if action == "show":
            self.window.deminiaturize_(None)
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            self.window.makeKeyAndOrderFront_(None)
            return {}
        if stop := self.take_turn(acting=action in ("press", "fill")):
            return {"error": stop}
        if action == "open":
            return self.load(job["url"])
        if action == "look":
            if job.get("scroll"):
                self.ask("scroll")
                self.settle(6.0)
            return self.result()
        if action == "form":
            return self.form(job["id"])
        if action == "allow":
            self.open_site = job["site"]
            return self.load(self.url())
        if action == "fill":
            return self.fill_in(job)
        if action == "press":
            if problem := self.press(job["id"], job["expected"]):
                return {"error": "press", "why": problem}
            self.settle(20.0)
            return self.result()
        raise ValueError(action)


def _bare(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text)).casefold()


def main() -> None:
    port, max_bytes, folder = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    # Without this, macOS refuses http:// pages.
    NSBundle.mainBundle().infoDictionary()["NSAppTransportSecurity"] = {
        "NSAllowsArbitraryLoads": True
    }
    app = AppKit.NSApplication.sharedApplication()
    # A window, but no Dock icon.
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    app.setMainMenu_(_edit_menu())
    app.finishLaunching()
    try:
        window = Window(port, max_bytes, folder)
    except reader.Stop as stop:
        say({"event": "closed", "why": str(stop)})
        return
    say({"event": "ready"})

    jobs: queue.Queue[str | None] = queue.Queue()

    def listen() -> None:
        for line in sys.stdin:
            jobs.put(line)
        jobs.put(None)

    threading.Thread(target=listen, daemon=True).start()
    checked = time.monotonic()
    while True:
        window.spin(0.03)
        if time.monotonic() - checked > 1.0:
            checked = time.monotonic()
            window.check()
        try:
            line = jobs.get_nowait()
        except queue.Empty:
            continue
        if line is None:
            return
        try:
            answer = window.do(json.loads(line))
        except Exception as exc:  # Alfred is told, and the window stays for the user.
            answer = {"error": "failed", "why": f"{type(exc).__name__}: {exc}"}
        say({"reply": answer})


if __name__ == "__main__":
    main()
