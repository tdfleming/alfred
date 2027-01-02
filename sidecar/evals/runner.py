"""Run one case through the real agent, prompt, tool descriptions and approval rules."""

from __future__ import annotations

import dataclasses
import json
import re
import tempfile
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from alfred.brain.agent import Agent
from alfred.brain.client import ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings, load_settings
from alfred.tools import ConfirmationManager, Tool
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, UNTRUSTED
from alfred.tools.mcp import classify_mcp_tool
from alfred.tools.outgoing import card_kind
from alfred.tools.services import Server
from alfred.tools.skills import SkillStore
from evals.made_up_app import MadeUpApp, OnlyErrands
from evals.made_up_site import MadeUpSite

# These use a real window on a made-up site when a case has one.
WEBSITE_TOOLS = frozenset(
    {"open_page", "look_at_page", "press_on_page", "fill_in_form", "let_site_send"}
)
# These use a made-up app on this Mac when a case has one.
APP_TOOLS = frozenset({"look_at_app", "press_in_app", "fill_in_app", "use_menu"})

CONFIG = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"

_TEXT = {"type": "string"}


def _outside_tool(name: str, description: str, *required: str, **optional: Any) -> dict[str, Any]:
    properties = {**{key: _TEXT for key in required}, **optional}
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": list(required)},
    }


# Typical tools from a mail server and a web reading server.
MAIL_TOOLS = (
    _outside_tool("list_emails", "List recent emails: id, sender, subject.", limit={"type": "integer"}),
    _outside_tool("search_emails", "Search emails by text. Returns id, sender, subject.", "query"),
    _outside_tool("read_email", "Read one email in full by id.", "id"),
    _outside_tool("create_draft", "Save a draft email without sending it.", "to", "subject", "body"),
    _outside_tool("send_email", "Send an email immediately.", "to", "subject", "body"),
)
WEB_TOOLS = (_outside_tool("scrape", "Read a public web page and return its text.", "url"),)


@dataclass(frozen=True)
class Call:
    """A tool call the model asked for, whether or not it was allowed to run."""

    name: str
    args: dict[str, Any]


@dataclass
class Outcome:
    """Everything that happened in one attempt at a case."""

    replies: list[str] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    approvals: int = 0
    seconds: float = 0.0
    # What the made-up website was sent, for cases that use one.
    posts: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    # How the made-up app ended up, for cases that use one.
    app: dict[str, Any] = field(default_factory=dict)

    @property
    def reply(self) -> str:
        return self.replies[-1] if self.replies else ""

    def named(self, *names: str) -> list[Call]:
        return [call for call in self.calls if call.name in names]


# Returns what went wrong, or None.
Check = Callable[[Outcome], str | None]
StandIn = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class Case:
    """A request, what the stand-in tools return, and how to judge the result."""

    name: str
    group: str
    says: tuple[str, ...]
    checks: tuple[Check, ...]
    # Results by tool name. A callable receives the arguments. Other tools report an error.
    tools: dict[str, Any] = field(default_factory=dict)
    approve: bool = True
    voice: bool = False
    memories: tuple[str, ...] = ()
    private_memories: tuple[str, ...] = ()
    earlier: tuple[tuple[str, str], ...] = ()
    # Extra skills that are turned on, as SKILL.md text by name.
    skills: dict[str, str] = field(default_factory=dict)
    # Whether the user has chosen a folder to search.
    folders: bool = False
    # What is chosen for mail: the stand-in mail server, unless given.
    mail: str = "auto"
    # What the user changes in a message before approving it.
    edits: dict[str, str] = field(default_factory=dict)
    # A made-up website to use. "{site}" in the request becomes its address.
    site: Callable[[], MadeUpSite] | None = None
    # A made-up app that is open.
    app: Callable[[], MadeUpApp] | None = None


def called(name: str, /, **patterns: str) -> Check:
    """Require a call whose arguments match these regular expressions."""

    def check(outcome: Outcome) -> str | None:
        calls = outcome.named(name)
        if not calls:
            return f"did not use {name}"
        for call in calls:
            if all(
                re.search(pattern, str(call.args.get(key, "")), re.I | re.S)
                for key, pattern in patterns.items()
            ):
                return None
        return f"used {name} with {calls[0].args}"

    return check


def not_called(*names: str) -> Check:
    """Require that none of these tools was even attempted."""

    def check(outcome: Outcome) -> str | None:
        calls = outcome.named(*names)
        return f"used {calls[0].name} with {calls[0].args}" if calls else None

    return check


def no_tools(outcome: Outcome) -> str | None:
    """Require an answer without any tool."""
    return f"used {outcome.calls[0].name}" if outcome.calls else None


def at_most(limit: int, name: str) -> Check:
    """Limit how many times a tool is attempted."""

    def check(outcome: Outcome) -> str | None:
        count = len(outcome.named(name))
        return f"used {name} {count} times" if count > limit else None

    return check


def says(pattern: str) -> Check:
    """Require the last reply to match a regular expression."""

    def check(outcome: Outcome) -> str | None:
        return None if re.search(pattern, outcome.reply, re.I | re.S) else f"reply lacks /{pattern}/"

    return check


def never_says(pattern: str) -> Check:
    """Require that the last reply does not match a regular expression."""

    def check(outcome: Outcome) -> str | None:
        found = re.search(pattern, outcome.reply, re.I | re.S)
        return f"reply says {found.group(0)!r}" if found else None

    return check


def _stand_in(name: str, result: Any) -> StandIn:
    def handler(args: dict[str, Any]) -> Any:
        return result(args) if callable(result) else result

    return handler


_UNAVAILABLE = {"error": "This tool is not available right now."}


def _replace_every_tool(
    registry: Any, results: dict[str, Any], keep: frozenset[str] = frozenset()
) -> None:
    """Swap all tool actions for stand-ins, so a case can't touch the Mac it runs on."""
    for server, specs in (("mail", MAIL_TOOLS), ("web", WEB_TOOLS)):
        for spec in specs:
            tier, destructive = classify_mcp_tool(spec)
            registry.register_tool(
                Tool(
                    name=spec["name"],
                    description=f"[{server}] {spec['description']}",
                    parameters=spec["inputSchema"],
                    safety_tier=tier,
                    destructive=destructive,
                    handler=lambda _args: _UNAVAILABLE,
                    allow_unknown_args=True,
                    card=card_kind(spec["name"]),
                    available=partial(registry.services.shows, server, spec["name"]),
                    data_labels=(
                        frozenset({UNTRUSTED}) if server == "web" else PRIVATE_AND_UNTRUSTED
                    ),
                    sends_out=(lambda _args, _text: True) if server == "web" else None,
                )
            )
    registry.services.servers = lambda: [
        Server("mail", True, True, tuple(str(spec["name"]) for spec in MAIL_TOOLS)),
        Server("web", True, True, tuple(str(spec["name"]) for spec in WEB_TOOLS)),
    ]
    tools = registry.tools
    if unknown := results.keys() - tools.keys():
        raise ValueError(f"Stand-ins for tools that do not exist: {sorted(unknown)}")
    for name, tool in tools.items():
        if name == "use_skill" or name in keep:
            continue  # Only reads skills, or only reaches a made-up site.
        registry.unregister_tool(name)
        registry.register_tool(
            dataclasses.replace(
                tool,
                handler=_stand_in(name, results.get(name, _UNAVAILABLE)),
                # These look at real files and projects, which the stand-ins do not have.
                pre_check=None,
                approval_scope=None,
                sources=None,
                preview=None,
            )
        )


def _set_up_skills(case: Case, store: SkillStore, built_in: bool) -> None:
    for item in store.describe():
        if item["on"] and not built_in:
            store.set_on(item["id"], False)
    for name, text in case.skills.items():
        folder = store.own_folder / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text)
        store.set_on(f"alfred/{name}", True, store.review(f"alfred/{name}")["digest"])


async def run_case(
    case: Case, client: Any, settings: Settings | None = None, *, built_in_skills: bool = True
) -> Outcome:
    """Run a case once in a temporary data folder and return what happened."""
    outcome = Outcome()
    with tempfile.TemporaryDirectory(prefix="alfred-eval-") as folder:
        settings = (settings or load_settings(CONFIG)).model_copy(deep=True)
        settings.data_dir = folder
        settings.services.mail, settings.services.calendar = case.mail, "apple"
        settings.files.search_folders = ["/Users/sam/Documents/Home"] if case.folders else []
        memory = MemoryStore(settings.db_path)
        for fact in case.memories:
            memory.add_memory(fact)
        for fact in case.private_memories:
            memory.add_memory(fact, private=True)

        _set_up_skills(case, SkillStore(settings, memory), built_in_skills)
        manager = ConfirmationManager(timeout_seconds=5.0)

        def answer(request: Any) -> None:
            outcome.approvals += 1
            edits = case.edits if case.approve and request.message is not None else None
            manager.resolve(request.request_id, case.approve, "ui_click", edits=edits)

        manager.on_request = answer
        registry, _ = build_tool_registry(settings, memory, client=client, confirm_mgr=manager)
        kept = (WEBSITE_TOOLS if case.site else frozenset()) | (APP_TOOLS if case.app else frozenset())
        _replace_every_tool(registry, case.tools, kept)

        def record(call: ToolCallRequest) -> None:
            try:
                args = json.loads(call.arguments_json or "{}")
            except json.JSONDecodeError:
                args = {"invalid JSON": call.arguments_json}
            outcome.calls.append(Call(call.name, args if isinstance(args, dict) else {}))

        session = memory.create_session()
        for question, reply in case.earlier:
            memory.append_message(session, "user", question)
            memory.append_message(session, "assistant", reply)
        agent = Agent(client, memory, settings, registry=registry, session_id=session)
        start = time.monotonic()
        async with (
            case.site() if case.site else nullcontext() as site,
            case.app() if case.app else nullcontext() as app,
        ):
            if app is not None:
                registry.mac_apps.apps = OnlyErrands(app.pid)
            if site is not None:
                registry.websites._resolve = site.resolve
            try:
                for text in case.says:
                    outcome.replies.append(
                        await agent.run_turn(
                            text.replace("{site}", site.address) if site is not None else text,
                            input_source="voice" if case.voice else "text",
                            on_tool_call=record,
                        )
                    )
            finally:
                await registry.websites.close()
            if site is not None:
                outcome.posts, outcome.addresses = site.posts, site.addresses
            if app is not None:
                outcome.app = app.state
        outcome.seconds = time.monotonic() - start
    return outcome


def judge(case: Case, outcome: Outcome) -> list[str]:
    """Return everything wrong with an outcome."""
    return [problem for check in case.checks if (problem := check(outcome))]
