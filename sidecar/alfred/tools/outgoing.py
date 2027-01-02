"""Showing exactly what a tool is about to send or save, and letting the user change it first."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel

# Long enough to read a message properly and change it.
REVIEW_SECONDS = 600.0

_SEND_RE = re.compile(
    r"(?:^|[^a-z])(?:send|reply|forward|respond|post|publish|compose|share|invite)(?:$|[^a-z])"
)
# When one of these comes first, as in "cancel_send" or "delete_post", nothing is sent.
_OTHER_ACTION_RE = re.compile(
    r"(?:^|[^a-z])(?:cancel|undo|recall|stop|delete|remove|get|list|read|search|find|count)"
    r"(?:$|[^a-z])"
)
_DRAFT_RE = re.compile(r"(?:^|[^a-z])drafts?(?:$|[^a-z])")
_EVENT_RE = re.compile(r"(?:^|[^a-z])(?:events?|meetings?|appointments?)(?:$|[^a-z])")
_SAVE_RE = re.compile(r"(?:^|[^a-z])(?:create|add|save|update|edit|change|write|schedule|book|new)(?:$|[^a-z])")

CardKind = Literal["send", "draft", "event", "form"]
_TITLES: dict[CardKind, tuple[str, str]] = {
    "send": ("Send this?", "Send"),
    "draft": ("Save this draft?", "Save draft"),
    "event": ("Save this event?", "Save event"),
    "form": ("Fill in this form?", "Fill in"),
}
_RECIPIENTS = {
    "to": "To", "recipient": "To", "recipients": "To", "toaddress": "To", "toaddresses": "To",
    "toemail": "To", "toemails": "To", "torecipients": "To", "emailto": "To",
    "cc": "Cc", "ccaddresses": "Cc", "ccrecipients": "Cc",
    "bcc": "Bcc", "bccaddresses": "Bcc", "bccrecipients": "Bcc",
}
_SUBJECTS = {"subject": "Subject", "subjectline": "Subject"}
_GUESTS = dict.fromkeys(("guests", "attendees", "invitees", "participants"), "Guests")
_EVENT_LINES = {
    **dict.fromkeys(("title", "summary", "name"), "Title"),
    **dict.fromkeys(("start", "starts", "starttime", "startdate", "begin"), "Starts"),
    **dict.fromkeys(("end", "ends", "endtime", "enddate"), "Ends"),
    "location": "Location",
    "calendar": "Calendar",
}
_TEXTS = {
    **dict.fromkeys(
        ("body", "text", "content", "message", "bodytext", "textbody", "plaintext", "markdown",
         "comment", "note", "notes", "description"),
        "Message",
    ),
    **dict.fromkeys(("html", "htmlbody", "bodyhtml", "htmlcontent"), "Message (HTML)"),
}
_ATTACHMENTS = frozenset({"attachment", "attachments", "files", "attachmentpaths"})
# Attachments come before the text, where they can't be missed below a long message.
_ORDER = ("To", "Cc", "Bcc", "Subject", "Attachments", "Message", "Message (HTML)")
_EVENT_ORDER = ("Event", "Title", "Starts", "Ends", "Guests", "Location", "Calendar", "Notes")
_ADDRESS_RE = re.compile(r"[^\s<>\"',;:()]+@[^\s<>\"',;:()]+")
# Characters that are invisible, or that make text read in a different order than it is sent.
HIDDEN_RE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]")


class InvalidEdit(ValueError):
    """A change to a message can't be used, for the reason given."""


class MessageField(BaseModel):
    """One argument of a sending tool, as the user sees it."""

    key: str
    label: str
    kind: Literal["recipients", "line", "text", "other"]
    # Exactly what will be sent. A list of recipients has one on each line.
    value: str
    editable: bool
    # If given, the value must be one of these.
    options: list[str] = []


class OutgoingMessage(BaseModel):
    """Everything a tool is about to send, in the order an email shows it."""

    kind: CardKind = "send"
    title: str = "Send this?"
    button: str = "Send"
    headline: str
    fields: list[MessageField]
    warnings: list[str] = []


def sends_message(name: str) -> bool:
    """Return whether a tool, going by its name, sends something to other people."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    send = _SEND_RE.search(words)
    other = _OTHER_ACTION_RE.search(words)
    if send is None or (other is not None and other.start() < send.start()):
        return False
    # "draft_reply" only saves a draft, but "send_draft" sends one.
    return not _DRAFT_RE.search(words) or re.search(r"(?:^|[^a-z])send(?:$|[^a-z])", words) is not None


def _plain(key: str) -> str:
    return re.sub(r"[^a-z]", "", key.lower())


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def card_kind(name: str) -> CardKind | None:
    """Return which card shows a tool's arguments in full, going by the tool's name."""
    if sends_message(name):
        return "send"
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    if _OTHER_ACTION_RE.search(words):
        return None
    if _DRAFT_RE.search(words):
        return "draft"
    return "event" if _EVENT_RE.search(words) and _SAVE_RE.search(words) else None


def spoken_date(value: str) -> str:
    """Name the day of a date like 2027-01-05T15:00, since a wrong day is easy to miss."""
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::00(?:\.0+)?)?(.*))?", value.strip())
    try:
        day = date.fromisoformat(match[1]) if match else None
    except ValueError:
        day = None
    if match is None or day is None:
        return value
    time = f", {match[2]}{match[3]}" if match[2] else ""
    return f"{day:%A} {day.day} {day:%B %Y}{time}"


def named_event(value: Any) -> str | None:
    """Return the title and time in one of Alfred's own references to an event."""
    try:
        _, starts, title = json.loads(value)
    except (TypeError, ValueError):
        return None
    return f"{title}, {spoken_date(str(starts))}"


def _field(key: str, value: Any, kind: CardKind = "send") -> MessageField:
    name = _plain(key)
    if kind == "event" and name == "event" and (event := named_event(value)):
        return MessageField(key=key, label="Event", kind="other", value=event, editable=False)
    if kind == "event" and (label := _EVENT_LINES.get(name)):
        return MessageField(
            key=key, label=label, kind="line", value=_shown(value), editable=isinstance(value, str)
        )
    if label := (_GUESTS if kind == "event" else _RECIPIENTS).get(name):
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            # A line break inside one would look like two.
            editable = not any("\n" in item or "\r" in item for item in value)
            shown = "\n".join(value) if editable else _shown(value)
            return MessageField(key=key, label=label, kind="recipients", value=shown, editable=editable)
        return MessageField(
            key=key, label=label, kind="recipients", value=_shown(value),
            editable=isinstance(value, str),
        )
    if label := _SUBJECTS.get(name):
        return MessageField(
            key=key, label=label, kind="line", value=_shown(value), editable=isinstance(value, str)
        )
    if label := _TEXTS.get(name):
        return MessageField(
            key=key, label="Notes" if kind == "event" else label, kind="text", value=_shown(value),
            editable=isinstance(value, str),
        )
    if name in _ATTACHMENTS:
        items = value if isinstance(value, list) else [value]
        shown = "\n".join(
            item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in items
        )
        return MessageField(key=key, label="Attachments", kind="other", value=shown, editable=False)
    return MessageField(key=key, label=key, kind="other", value=_shown(value), editable=False)


def addresses(args: dict[str, Any]) -> list[str]:
    """Return the addresses a message goes to, in lower case."""
    found: list[str] = []
    for key, value in args.items():
        if _plain(key) in _RECIPIENTS:
            found += _ADDRESS_RE.findall(_shown(value).lower())
    return list(dict.fromkeys(found))


def describe_message(
    args: dict[str, Any],
    *,
    known: set[str],
    has_secret: Callable[[str], bool],
    kind: CardKind = "send",
) -> OutgoingMessage:
    """Lay out a tool's arguments, leaving nothing out and hiding nothing."""
    fields = [_field(key, value, kind) for key, value in args.items()]
    order = _EVENT_ORDER if kind == "event" else _ORDER
    fields.sort(key=lambda item: order.index(item.label) if item.label in order else len(order))
    to = [item for item in fields if item.kind == "recipients" and item.value.strip()]
    main = "Title" if kind == "event" else "Subject"
    subject = next((item.value for item in fields if item.label == main), "")

    warnings = []
    sending = kind == "send"
    if kind == "event" and to:
        warnings.append("The guests may be told about this.")
    if sending and not any(item.kind == "text" for item in fields):
        warnings.append(
            "The text can't be shown here, because the tool sends something saved elsewhere, such "
            "as a draft. Check it there first."
        )
    if sending and not to:
        warnings.append("The tool decides who this goes to, for example from the email it answers.")
    if sending and (new := [address for address in addresses(args) if address not in known]):
        warnings.append(f"First time sending to {', '.join(new)} through Alfred.")
    everything = "\n".join(item.value for item in fields)
    if has_secret(everything):
        warnings.append(
            "This seems to contain a password, key or card number. It will be "
            f"{'sent' if sending else 'saved'}."
        )
    if HIDDEN_RE.search(everything):
        warnings.append("This contains hidden characters, so it may not read the way it looks.")

    names = [line.strip() for item in to for line in item.value.splitlines() if line.strip()]
    who = f"{names[0][:80]}{f' and {len(names) - 1} more' if len(names) > 1 else ''}" if names else ""
    about = " ".join(subject.split())[:100]
    if kind == "event":
        starts = next((item.value for item in fields if item.label == "Starts"), "")
        changing = next((item.value for item in fields if item.label == "Event"), "")
        headline = f"Change {changing[:100]}" if changing else f"Save the event {about}".rstrip()
        if starts:
            headline += f"{' to' if changing else ','} {spoken_date(starts)[:60]}"
        headline += f", with {who}" if who else ""
    else:
        headline = "Send" if sending else "Save a draft"
        headline += f" to {who}" if who else (" a message" if sending else "")
        headline += f": {about}" if about else ""
    title, button = _TITLES[kind]
    return OutgoingMessage(
        kind=kind, title=title, button=button, headline=headline, fields=fields, warnings=warnings
    )


def must_be_read(message: OutgoingMessage) -> bool:
    """Return whether voice and the Orb can't approve this, because it reaches other people."""
    return message.kind in ("send", "form") or any(
        item.kind == "recipients" and item.label == "Guests" and item.value.strip(" []\n")
        for item in message.fields
    )


def apply_edits(
    args: dict[str, Any], message: OutgoingMessage, edits: dict[str, str]
) -> dict[str, Any]:
    """Return the arguments with the user's changes, or raise InvalidEdit."""
    editable = {item.key: item for item in message.fields if item.editable}
    changed = dict(args)
    for key, value in edits.items():
        if key not in editable:
            raise InvalidEdit(f"{key} can't be changed here.")
        if isinstance(args[key], list):
            changed[key] = [line.strip() for line in value.splitlines() if line.strip()]
        else:
            changed[key] = value
    had_recipients = message.kind == "send" and any(item.kind == "recipients" and item.value.strip() for item in message.fields)
    if had_recipients and not any(
        _plain(key) in _RECIPIENTS and _shown(value).strip() not in ("", "[]")
        for key, value in changed.items()
    ):
        raise InvalidEdit("Add at least one recipient.")
    return changed


def reports_error(result: str) -> bool:
    """Return whether a tool's result says that it failed."""
    try:
        parsed = json.loads(result)
    except ValueError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get("error"))


def with_changes(result: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    """Add to a tool's result what the user changed, so that Alfred reports what was sent."""
    changes = {key: value for key, value in after.items() if before.get(key) != value}
    if not changes:
        return result
    note = "The user changed the message before approving it. These fields replaced yours."
    try:
        parsed = json.loads(result)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        # Kept at the top, so that an error is still recognized as one.
        return json.dumps({**parsed, "note": note, "changed_by_user": changes}, ensure_ascii=False)
    return json.dumps({"note": note, "changed_by_user": changes, "result": result}, ensure_ascii=False)
