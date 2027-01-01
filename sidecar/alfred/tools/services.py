"""Which mail and calendar Alfred uses: Apple's own, or a connected MCP server's."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from alfred.brain.memory import MemoryStore
from alfred.config import Settings

Kind = Literal["mail", "calendar"]
KINDS: tuple[Kind, ...] = ("mail", "calendar")

AUTOMATIC = "auto"
APPLE = "apple"
OFF = "off"
MCP_PREFIX = "mcp:"

_APPLE_NAMES: dict[Kind, str] = {"mail": "Apple Mail", "calendar": "Apple Calendar"}
# Words in a tool's name that say what it works on.
_WORDS: dict[Kind, re.Pattern[str]] = {
    "mail": re.compile(
        r"(?:^|_)(?:e?mails?|inbox|mailbox(?:es)?|threads?|drafts?|messages?|folders?|labels?|send|"
        r"reply|forward)(?:$|_)"
    ),
    "calendar": re.compile(
        r"(?:^|_)(?:calendars?|events?|free_time|free_busy|availability|invitations?|meetings?)(?:$|_)"
    ),
}
# Enough to tell a mail server from a chat or issue tracker, which also has messages and threads.
_TELLTALE: dict[Kind, re.Pattern[str]] = {
    "mail": re.compile(r"(?:^|_)(?:e?mails?|inbox|mailbox(?:es)?|drafts?)(?:$|_)"),
    "calendar": re.compile(r"(?:^|_)(?:list|get|search|find|read)_(?:\w+_)?(?:events?|calendars?)(?:$|_)"),
}


@dataclass(frozen=True)
class Server:
    """A configured MCP server and the names of its tools, if it is connected."""

    name: str
    enabled: bool
    connected: bool
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class Provider:
    """What is used for mail or calendar now."""

    choice: str  # "apple", "off" or "mcp:<server>"
    label: str
    connected: bool

    @property
    def server(self) -> str | None:
        return self.choice.removeprefix(MCP_PREFIX) if self.choice.startswith(MCP_PREFIX) else None


def _words(name: str) -> str:
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    return re.sub(r"[^a-z0-9]+", "_", snake)


def tool_kind(name: str) -> Kind | None:
    """Return whether a tool works on mail or a calendar, going by its name."""
    words = _words(name)
    # Calendar first, so that replying to an invitation isn't mail.
    return next((kind for kind in ("calendar", "mail") if _WORDS[kind].search(words)), None)  # type: ignore[return-value]


def offers(tools: Iterable[str], kind: Kind) -> bool:
    """Return whether a server with these tools handles mail or a calendar."""
    return any(_TELLTALE[kind].search(_words(name)) for name in tools)


class Services:
    """Decides what is used for mail and calendar, and hides the tools of everything else."""

    def __init__(self, settings: Settings, memory: MemoryStore) -> None:
        self.settings = settings
        self.memory = memory
        # Set once the MCP servers are known.
        self.servers: Callable[[], list[Server]] = list
        # Asked for every tool on every turn, so kept here as well as in the database.
        self._last: dict[Kind, str | None] = {
            kind: memory.get_kv(f"service_{kind}") for kind in KINDS
        }

    def provider(self, kind: Kind) -> Provider:
        """Return what to use. A chosen server that is missing is never silently replaced."""
        choice = str(getattr(self.settings.services, kind))
        servers = {server.name: server for server in self.servers()}
        if choice == AUTOMATIC:
            able = [s.name for s in servers.values() if s.connected and offers(s.tools, kind)]
            last = self._last[kind]
            if last in servers and servers[last].enabled:
                # Still the one in use, even while it is disconnected.
                name = last if last in able or not servers[last].connected else None
            else:
                name = None
            name = name or (able[0] if able else None)
            if name is not None and name != last:
                self._last[kind] = name
                self.memory.set_kv(f"service_{kind}", name)
            choice = f"{MCP_PREFIX}{name}" if name is not None else APPLE
        if choice.startswith(MCP_PREFIX):
            name = choice.removeprefix(MCP_PREFIX)
            server = servers.get(name)
            return Provider(choice, name, server is not None and server.connected)
        if choice == OFF:
            return Provider(OFF, "nothing", False)
        return Provider(APPLE, _APPLE_NAMES[kind], True)

    def uses_apple(self, kind: Kind) -> bool:
        return self.provider(kind).choice == APPLE

    def shows(self, server_name: str, tool_name: str) -> bool:
        """Return whether a server's tool is offered, which its mail may not be if unused."""
        kind = tool_kind(tool_name)
        if kind is None or self.provider(kind).server == server_name:
            return True
        server = next((s for s in self.servers() if s.name == server_name), None)
        # Only a server that really handles this kind is a rival. Others keep their tools.
        return server is None or not offers(server.tools, kind)

    def prompt(self) -> str:
        """Tell the model which mail and calendar to use."""
        lines = []
        for kind in KINDS:
            provider = self.provider(kind)
            if provider.choice == OFF:
                lines.append(f"- {kind.capitalize()}: turned off by the user in Settings.")
            elif provider.server is None:
                lines.append(f"- {kind.capitalize()}: {provider.label}.")
            elif provider.connected:
                lines.append(f"- {kind.capitalize()}: the tools marked [{provider.server}].")
            else:
                lines.append(
                    f"- {kind.capitalize()}: {provider.server}, which is not connected now. Say so, "
                    "and do not use anything else for it."
                )
        return "\n".join(["Mail and calendar:", *lines])

    def describe(self) -> dict[str, Any]:
        """Return what is in use and what can be chosen, for Settings."""
        servers = self.servers()
        result: dict[str, Any] = {}
        for kind in KINDS:
            provider = self.provider(kind)
            ranked = sorted(servers, key=lambda s: (not offers(s.tools, kind), s.name))
            result[kind] = {
                "using": provider.choice,
                "label": provider.label,
                "connected": provider.connected,
                "options": [
                    {"value": AUTOMATIC, "label": "Choose for me"},
                    {"value": APPLE, "label": _APPLE_NAMES[kind]},
                    *(
                        {
                            "value": f"{MCP_PREFIX}{s.name}",
                            "label": s.name
                            if offers(s.tools, kind) or not s.connected
                            else f"{s.name} (no {kind} tools found)",
                        }
                        for s in ranked
                        if s.enabled
                    ),
                    {"value": OFF, "label": "None"},
                ],
            }
        return result
