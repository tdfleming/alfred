"""Apps that Alfred never looks into or acts in, whoever asks."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class RunningApp:
    """An app that is open now."""

    pid: int
    name: str
    bundle: str = ""
    parent: int = 0


_ALFRED = "com.tony.alfred"
_GROUPS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "asks for a password or permission, which is for the user to answer",
        re.compile(
            r"com\.apple\.(?:securityagent|loginwindow|localauthentication.*|usernotificationcenter|"
            r"coreservices\.uiagent|coreservicesuiagent|tccd|authorizationhost|"
            r"screensaver.*|accessibility\.universalaccessauthwarn)"
        ),
    ),
    (
        "holds passwords",
        re.compile(
            r"com\.apple\.(?:keychainaccess|passwords.*)|com\.(?:1password|agilebits)\..*|"
            r"com\.bitwarden\..*|com\.lastpass\..*|com\.dashlane\..*|org\.keepassxc\..*|"
            r"com\.(?:strongbox|markmcguill\.strongbox).*|in\.sinew\.enpass.*|me\.proton\.pass.*|"
            r"com\.nordpass\..*|com\.keepersecurity\..*|com\.callpod\.keeper.*"
        ),
    ),
    (
        "can run any command",
        re.compile(
            r"com\.apple\.(?:terminal|scripteditor2|automator)|com\.googlecode\.iterm2|dev\.warp\..*|"
            r"com\.mitchellh\.ghostty|net\.kovidgoyal\.kitty|(?:org|io)\.alacritty|"
            r"com\.github\.wez\.wezterm|co\.zeit\.hyper|org\.tabby|com\.termius.*"
        ),
    ),
    (
        "is a web browser with the user's own accounts in it. For websites, use open_page",
        re.compile(
            r"com\.apple\.safari.*|com\.google\.chrome.*|org\.chromium\..*|org\.mozilla\..*|"
            r"com\.microsoft\.edgemac.*|com\.brave\.browser.*|company\.thebrowser\..*|"
            r"com\.operasoftware\..*|com\.vivaldi\..*|com\.duckduckgo\.macos.*|com\.kagi\..*|"
            r"app\.zen-browser\..*|ai\.perplexity\..*|com\.openai\.atlas.*"
        ),
    ),
)
# For apps without an identifier macOS knows, and ones not listed above.
_NAMES = re.compile(
    r"\b(?:alfred|keychain|passwords?|1password|bitwarden|terminal|iterm2?|script editor|safari|"
    r"google chrome|firefox|securityagent|loginwindow)\b",
    re.IGNORECASE,
)
# A terminal inside another app, such as a code editor.
_TERMINAL_RE = re.compile(r"\bterminal\b", re.IGNORECASE)
_PRIVACY_PANE_RE = re.compile(r"privacy (?:&|and) security", re.IGNORECASE)
_SETTINGS = "com.apple.systempreferences"

# Commands that do what using one of these apps would.
BLOCKED_COMMANDS: tuple[str, ...] = (
    r"(?i)\bsecurity[\"']?\s+(?:-\S+\s+)*(?:-i\b|dump-keychain|(?:find|add|delete)-(?:generic|internet)-password|"
    r"export\b|unlock-keychain|set-key(?:chain-password|-partition-list)|authorizationdb)",
    r"(?i)\btccutil\b",
    # Pressing and typing through a script, and scripts for apps that are off limits.
    r"(?is)\bosascript\b.*\bsystem events\b.*\b(?:keystroke|key code|click|process(?:es)?|perform action|AX\w+)\b",
    r"(?is)\bosascript\b.*\b(?:application|app)\b\W{1,6}(?:keychain access|passwords|terminal|iterm2?|"
    r"1password\b[^\"']*|bitwarden|safari|google chrome|firefox|alfred)\b",
)


def is_alfred(app: RunningApp) -> bool:
    """Return whether an app is Alfred, or a window he opened."""
    return (
        app.bundle.lower() == _ALFRED
        or app.pid in (os.getpid(), os.getppid())
        or app.parent == os.getpid()
    )


def why_off_limits(app: RunningApp) -> str | None:
    """Return why Alfred must leave an app alone, or None if he may use it."""
    bundle = app.bundle.lower()
    if is_alfred(app):
        # Otherwise he could approve his own requests.
        return _say("Alfred's own window", "shows the cards the user approves")
    for reason, pattern in _GROUPS:
        if pattern.fullmatch(bundle):
            return _say(app.name, reason)
    if _NAMES.search(app.name):
        return _say(app.name, "may hold passwords, accounts or commands")
    return None


def why_named_off_limits(name: str) -> str | None:
    """Judge an app that isn't open by its name alone."""
    return _say(name, "may hold passwords, accounts or commands") if _NAMES.search(name) else None


def why_part_off_limits(app: RunningApp, name: str, *, content: bool = False) -> str | None:
    """Return why one button, menu or field of an allowed app is off limits.

    Content, such as a file in a list, may be called Terminal without being one.
    """
    if app.bundle.lower() == _SETTINGS and _PRIVACY_PANE_RE.fullmatch(name.strip()):
        return _say("Privacy & Security", "decides what apps may do")
    if not content and _TERMINAL_RE.search(name):
        return _say(f"The terminal in {app.name}", "can run any command")
    return None


def why_window_off_limits(app: RunningApp, title: str, text: str) -> str | None:
    """Return why an allowed app's window, as it is now, must be left alone."""
    # Its pages have titles of their own, but it stays selected in the list beside them.
    inside = re.search(r'row "privacy (?:&|and) security" \(selected\)', text, re.IGNORECASE)
    if app.bundle.lower() == _SETTINGS and (inside or _PRIVACY_PANE_RE.fullmatch(title.strip())):
        return _say("Privacy & Security", "decides what apps may do")
    return None


def _say(name: str, reason: str) -> str:
    return (
        f"{name} is off limits to Alfred, because it {reason}. Stop and tell the user. Don't look "
        "for another way, such as a command or a click."
    )
