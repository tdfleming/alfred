"""Load one web page in macOS's WebKit and print its visible text as JSON.

Run as a script in a separate process: `webkit_reader.py URL PROXY_PORT SECONDS MAX_BYTES FOLDER`.
Stopping it also stops the processes WebKit starts. If any protection can't be set up, the page is
not loaded.
"""

from __future__ import annotations

import ctypes
import json
import sys
import time
from typing import Any

import AppKit
import objc
import WebKit
from Foundation import NSURL, NSBundle, NSDate, NSObject, NSRunLoop, NSURLRequest

USER_AGENT = "Mozilla/5.0 (compatible; Alfred)"
MAX_TEXT_CHARS = 2_000_000
# A page is finished once its text has stopped changing for this long.
SETTLE_SECONDS = 1.5
# A page with almost no text may still be starting, so it gets longer.
SPARSE_CHARS = 200
SPARSE_SECONDS = 8.0

_USER = "^[a-z]+://([^/@]*@)?"
_NAME = "^[a-z]+://([^/]*[.@])?"
# WebKit skips the proxy for this Mac's own address, so these rules are what protects it. They
# refuse every numeric address and every name that only means something on a local network.
# WebKit tidies addresses first, so 0x7f000001 arrives as 127.0.0.1.
LOCAL_ADDRESSES = [
    f"{_USER}[0-9.]+[:/]",
    f"{_USER}[0-9.]+$",
    f"{_USER}\\[",
    f"{_NAME}localhost\\.?[:/]",
    f"{_NAME}localhost\\.?$",
    f"{_NAME}local\\.?[:/]",
    f"{_NAME}local\\.?$",
    f"{_USER}[^/.:]+[:/]",
    "^file:",
    "^ftp:",
]


class Stop(Exception):
    """The page can't be read, for the reason given."""


def spin(seconds: float) -> None:
    """Let WebKit work for a moment."""
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


def wait_for(box: list[Any], seconds: float) -> Any:
    """Return what a callback puts in the box, or None if it takes too long."""
    end = time.monotonic() + seconds
    while not box and time.monotonic() < end:
        spin(0.02)
    return box[0] if box else None


def proxy_settings(port: int) -> Any:
    """Describe the proxy, with no going around it if it fails."""
    network = ctypes.CDLL("/System/Library/Frameworks/Network.framework/Network")
    network.nw_endpoint_create_host.restype = ctypes.c_void_p
    network.nw_endpoint_create_host.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    network.nw_proxy_config_create_http_connect.restype = ctypes.c_void_p
    network.nw_proxy_config_create_http_connect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    network.nw_proxy_config_set_failover_allowed.restype = None
    network.nw_proxy_config_set_failover_allowed.argtypes = [ctypes.c_void_p, ctypes.c_bool]
    endpoint = network.nw_endpoint_create_host(b"127.0.0.1", str(port).encode())
    settings = network.nw_proxy_config_create_http_connect(endpoint, None)
    if not settings:
        raise Stop("unavailable")
    network.nw_proxy_config_set_failover_allowed(settings, False)
    return objc.objc_object(c_void_p=settings)


def block(trigger: dict[str, Any]) -> dict[str, Any]:
    """Return a rule that stops matching requests."""
    return {"trigger": trigger, "action": {"type": "block"}}


def compile_rules(folder: str, rules: list[dict[str, Any]]) -> Any:
    """Compile blocking rules, or stop, since a page must never load without them."""
    store = WebKit.WKContentRuleListStore.storeWithURL_(NSURL.fileURLWithPath_(folder))
    box: list[Any] = []
    store.compileContentRuleListForIdentifier_encodedContentRuleList_completionHandler_(
        "alfred", json.dumps(rules), lambda compiled, _error: box.append(compiled)
    )
    compiled = wait_for(box, 10)
    if compiled is None:
        raise Stop("unavailable")
    return compiled


def blocking_rules(folder: str) -> Any:
    """Compile the rules that block local addresses, and everything that isn't text."""
    rules = [block({"url-filter": address}) for address in LOCAL_ADDRESSES]
    rules.append(block({"url-filter": ".*", "resource-type": ["image", "media", "font"]}))
    return compile_rules(folder, rules)


def memory_used(pid: int) -> int:
    """Return how many bytes of memory a process uses, or -1 if macOS doesn't say."""
    # struct rusage_info_v0: a 16-byte ID, then 64-bit numbers. The eighth is the footprint.
    usage = (ctypes.c_uint64 * 32)()
    if ctypes.CDLL(None).proc_pid_rusage(pid, 0, ctypes.byref(usage)) != 0:
        return -1
    return int(usage[9])


class Watcher(NSObject):
    """Hears what happens to the page, and refuses downloads and new windows."""

    finished = False
    problem = ""

    def webView_didFinishNavigation_(self, _view: Any, _navigation: Any) -> None:
        self.finished = True

    def webView_didFailNavigation_withError_(self, _view: Any, _nav: Any, _error: Any) -> None:
        self.problem = self.problem or "failed"

    def webView_didFailProvisionalNavigation_withError_(
        self, _view: Any, _navigation: Any, _error: Any
    ) -> None:
        self.problem = self.problem or "failed"

    def webViewWebContentProcessDidTerminate_(self, _view: Any) -> None:
        self.problem = "failed"

    def webView_decidePolicyForNavigationResponse_decisionHandler_(
        self, _view: Any, answer: Any, decide: Any
    ) -> None:
        response = answer.response()
        if answer.isForMainFrame() and response.respondsToSelector_("statusCode"):
            if response.statusCode() >= 400:
                self.problem = "refused"
        allowed = answer.canShowMIMEType() and not self.problem
        decide(
            WebKit.WKNavigationResponsePolicyAllow
            if allowed
            else WebKit.WKNavigationResponsePolicyCancel
        )

    def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(
        self, _view: Any, _configuration: Any, _action: Any, _features: Any
    ) -> None:
        return None


def make_view(port: int, folder: str) -> Any:
    """Set up a page with an empty profile and every protection on."""
    store = WebKit.WKWebsiteDataStore.nonPersistentDataStore()
    configuration = WebKit.WKWebViewConfiguration.alloc().init()
    preferences = configuration.preferences()
    if not (
        store.respondsToSelector_("setProxyConfigurations:")  # macOS 14
        and preferences.respondsToSelector_("_setPeerConnectionEnabled:")
        and WebKit.WKWebView.instancesRespondToSelector_("_webProcessIdentifier")
    ):
        raise Stop("unavailable")
    store.setProxyConfigurations_([proxy_settings(port)])
    configuration.setWebsiteDataStore_(store)
    configuration.userContentController().addContentRuleList_(blocking_rules(folder))
    configuration.setMediaTypesRequiringUserActionForPlayback_(WebKit.WKAudiovisualMediaTypeAll)
    # WebRTC connects without using the proxy.
    preferences._setPeerConnectionEnabled_(False)
    preferences.setJavaScriptCanOpenWindowsAutomatically_(False)
    # Tall, so that pages which load more as you scroll show more at once.
    view = WebKit.WKWebView.alloc().initWithFrame_configuration_(((0, 0), (1280, 2400)), configuration)
    view.setCustomUserAgent_(USER_AGENT)
    return view


def read(url: str, port: int, seconds: float, max_bytes: int, folder: str) -> dict[str, Any]:
    """Load a page, wait for its text to settle, and return it."""
    start = time.monotonic()
    view = make_view(port, folder)
    watcher = Watcher.alloc().init()
    view.setNavigationDelegate_(watcher)
    view.setUIDelegate_(watcher)
    view.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))

    unknown = 0

    def check() -> None:
        nonlocal unknown
        if pid := view._webProcessIdentifier():
            used = memory_used(pid)
            if used > max_bytes:
                raise Stop("memory")
            # A process that has just ended can't be measured, but this shouldn't go on.
            unknown = unknown + 1 if used < 0 else 0
            if unknown > 20:
                raise Stop("unavailable")
        if watcher.problem:
            raise Stop(watcher.problem)

    def ask(script: str) -> Any:
        """Run a script out of the page's reach, so that the page can't change the answer."""
        box: list[Any] = []
        view.evaluateJavaScript_inFrame_inContentWorld_completionHandler_(
            script, None, WebKit.WKContentWorld.defaultClientWorld(),
            lambda answer, _error: box.append((answer,)),
        )
        while not box:
            if time.monotonic() - start > seconds:
                raise Stop("time")
            check()
            spin(0.05)
        return box[0][0]

    length, since = -1, start
    while (now := time.monotonic()) - start < seconds - 1:
        spin(0.1)
        check()
        current = int(ask("document.body ? document.body.innerText.length : 0") or 0)
        if current != length:
            length, since = current, now
        if (
            watcher.finished
            and now - since > SETTLE_SECONDS
            and (length >= SPARSE_CHARS or now - start > SPARSE_SECONDS)
        ):
            break
    text = ask(f"document.body ? document.body.innerText.slice(0, {MAX_TEXT_CHARS}) : ''")
    return {
        "url": str(view.URL().absoluteString()) if view.URL() else url,
        "title": str(view.title() or ""),
        "text": str(text or ""),
    }


def main() -> None:
    url, port, seconds, max_bytes, folder = sys.argv[1:]
    # Without this, macOS refuses http:// pages.
    NSBundle.mainBundle().infoDictionary()["NSAppTransportSecurity"] = {
        "NSAllowsArbitraryLoads": True
    }
    # No Dock icon or menu bar.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyProhibited
    )
    try:
        result = read(url, int(port), float(seconds), int(max_bytes), folder)
    except Stop as stop:
        result = {"error": str(stop)}
    json.dump(result, sys.stdout)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
