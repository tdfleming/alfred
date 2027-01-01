"""Reading, drafting and sending with Apple Mail, through its own scripting commands."""

from __future__ import annotations

import asyncio
import json
import re
import time
from email.utils import getaddresses
from typing import Any

from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, ApprovalScope
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier
from alfred.tools.services import Services
from alfred.tools.web import select_text

SCRIPT_SECONDS = 40.0
MAX_LISTED = 50
MAX_TEXT_CHARS = 20_000
# Between records and between their fields. Mail never contains these.
_RECORD, _FIELD = "\x1e", "\x1f"

# Arguments always arrive as `argv`, so nothing in them can become part of a script.
_HELPERS = """
property recordMark : character id 30
property fieldMark : character id 31
on two(n)
	return text -2 thru -1 of ("0" & (n as integer))
end two
on stamp(d)
	if d is missing value then return ""
	return ((year of d) as text) & "-" & two((month of d) as integer) & "-" & two(day of d) & "T" & two(hours of d) & ":" & two(minutes of d)
end stamp
on joined(theList, mark)
	set saved to AppleScript's text item delimiters
	set AppleScript's text item delimiters to mark
	set theText to theList as text
	set AppleScript's text item delimiters to saved
	return theText
end joined
on split(theText, mark)
	if theText is "" then return {}
	set saved to AppleScript's text item delimiters
	set AppleScript's text item delimiters to mark
	set theList to text items of theText
	set AppleScript's text item delimiters to saved
	return theList
end split
on findBox(boxName, accountName)
	tell application "Mail"
		if accountName is "" then
			if boxName is "" or boxName is "inbox" then return inbox
			if boxName is "sent" then return sent mailbox
			if boxName is "drafts" then return drafts mailbox
			if boxName is "junk" then return junk mailbox
			if boxName is "trash" then return trash mailbox
			repeat with anAccount in accounts
				if exists mailbox boxName of anAccount then return mailbox boxName of anAccount
			end repeat
			error "There is no mail folder named " & boxName & "."
		end if
		return mailbox boxName of account accountName
	end tell
end findBox
on findMessage(theID, boxName, accountName, theSubject)
	set theBox to findBox(boxName, accountName)
	tell application "Mail"
		set found to (messages of theBox whose id is (theID as integer))
		if (count of found) is 0 then error "That message is no longer there. Search again."
		set theMessage to item 1 of found
		if (subject of theMessage) is not theSubject then error "That is a different message now. Search again."
		return theMessage
	end tell
end findMessage
"""

SEARCH = _HELPERS + """
on run argv
	set {theText, boxName, accountName, unreadOnly, theDays, theLimit} to argv
	set theBox to findBox(boxName, accountName)
	set cutoff to (current date) - ((theDays as integer) * days)
	set theRows to {}
	with timeout of 35 seconds
		tell application "Mail"
			if theText is "" and unreadOnly is "yes" then
				set found to (messages of theBox whose date received > cutoff and read status is false)
			else if theText is "" then
				set found to (messages of theBox whose date received > cutoff)
			else if unreadOnly is "yes" then
				set found to (messages of theBox whose date received > cutoff and read status is false and (subject contains theText or sender contains theText))
			else
				set found to (messages of theBox whose date received > cutoff and (subject contains theText or sender contains theText))
			end if
			set total to count of found
			if total > 0 then
				-- Mail usually lists the newest first, but doesn't promise to.
				set newestFirst to (date received of item 1 of found) ≥ (date received of item total of found)
				repeat with n from 1 to total
					if n > (theLimit as integer) then exit repeat
					if newestFirst then
						set m to item n of found
					else
						set m to item (total - n + 1) of found
					end if
					set theFolder to mailbox of m
					set end of theRows to my joined({id of m, name of theFolder, name of account of theFolder, subject of m, sender of m, my stamp(date received of m), read status of m, was replied to of m}, my fieldMark)
				end repeat
			end if
		end tell
	end timeout
	return joined({total as text} & theRows, recordMark)
end run
"""

READ = _HELPERS + """
on run argv
	set {theID, boxName, accountName, theSubject} to argv
	with timeout of 35 seconds
		set m to findMessage(theID, boxName, accountName, theSubject)
		tell application "Mail"
			set toList to address of to recipients of m
			set ccList to address of cc recipients of m
			set fileNames to {}
			try
				set fileNames to name of mail attachments of m
			end try
			return my joined({subject of m, sender of m, reply to of m, my stamp(date received of m), my joined(toList, ", "), my joined(ccList, ", "), my joined(fileNames, linefeed), content of m}, my fieldMark)
		end tell
	end timeout
end run
"""

FOLDERS = _HELPERS + """
on run argv
	set theRows to {}
	with timeout of 35 seconds
		tell application "Mail"
			repeat with anAccount in accounts
				if enabled of anAccount then
					repeat with aBox in mailboxes of anAccount
						set end of theRows to my joined({name of anAccount, name of aBox, unread count of aBox}, my fieldMark)
					end repeat
				end if
			end repeat
		end tell
	end timeout
	return joined(theRows, recordMark)
end run
"""

WRITE = _HELPERS + """
on addPeople(theMessage, thePeople, theKind)
	repeat with person in split(thePeople, recordMark)
		set {theName, theAddress} to split(person, fieldMark)
		tell application "Mail"
			if theKind is "to" then
				make new to recipient at end of to recipients of theMessage with properties {name:theName, address:theAddress}
			else if theKind is "cc" then
				make new cc recipient at end of cc recipients of theMessage with properties {name:theName, address:theAddress}
			else
				make new bcc recipient at end of bcc recipients of theMessage with properties {name:theName, address:theAddress}
			end if
		end tell
	end repeat
end addPeople
on addressesIn(thePeople)
	set found to {}
	repeat with person in split(thePeople, recordMark)
		set end of found to item 2 of split(person, fieldMark)
	end repeat
	return joined(found, ",")
end addressesIn
on run argv
	set {theAction, toPeople, ccPeople, bccPeople, theSubject, theText, theID, boxName, accountName, oldSubject} to argv
	with timeout of 35 seconds
		if theID is "" then
			tell application "Mail" to set newMessage to make new outgoing message with properties {subject:theSubject, content:theText, visible:false}
		else
			set original to findMessage(theID, boxName, accountName, oldSubject)
			tell application "Mail"
				-- Keeps the conversation together. Everything else is set to what the user approved.
				set newMessage to reply original opening window no
				delete every to recipient of newMessage
				delete every cc recipient of newMessage
				delete every bcc recipient of newMessage
				set subject of newMessage to theSubject
				set content of newMessage to theText
			end tell
		end if
		addPeople(newMessage, toPeople, "to")
		addPeople(newMessage, ccPeople, "cc")
		addPeople(newMessage, bccPeople, "bcc")
		set wanted to addressesIn(toPeople) & "|" & addressesIn(ccPeople) & "|" & addressesIn(bccPeople)
		tell application "Mail"
			-- Send only if Mail really holds what was approved.
			set nowTo to my joined(address of to recipients of newMessage, ",")
			set nowCc to my joined(address of cc recipients of newMessage, ",")
			set nowBcc to my joined(address of bcc recipients of newMessage, ",")
			set nowSubject to subject of newMessage
			set nowText to content of newMessage as text
			if theAction is "send" then
				if (nowTo & "|" & nowCc & "|" & nowBcc) is not wanted or nowSubject is not theSubject or nowText does not contain theText then
					close newMessage saving yes
					error "Mail changed the message, so it was saved as a draft and not sent."
				end if
				if not (send newMessage) then error "Mail could not send it."
				return "sent"
			end if
			save newMessage
			return "saved"
		end tell
	end timeout
end run
"""

MOVE = _HELPERS + """
on run argv
	set {theID, boxName, accountName, theSubject, newBox} to argv
	with timeout of 35 seconds
		set m to findMessage(theID, boxName, accountName, theSubject)
		if newBox is in {"trash", "junk", "inbox"} then
			set target to findBox(newBox, "")
		else
			set target to findBox(newBox, accountName)
		end if
		tell application "Mail" to move m to target
	end timeout
	return "moved"
end run
"""

ACCOUNTS = _HELPERS + """
on run argv
	with timeout of 35 seconds
		tell application "Mail" to set theNames to name of (accounts whose enabled is true)
	end timeout
	return joined(theNames, recordMark)
end run
"""


class MailError(Exception):
    """Mail could not do what was asked, for a reason the user can act on."""


def _explain(stderr: str) -> str:
    """Turn a script's error into something useful."""
    if "-1743" in stderr:
        return (
            "macOS has not allowed Alfred to use Mail. The user can turn it on in System Settings, "
            "under Privacy & Security, Automation, Alfred."
        )
    if "-1712" in stderr:
        return "Mail took too long to answer. Try fewer days or a smaller folder."
    if "-600" in stderr or "-10810" in stderr:
        return "Mail could not be opened."
    found = re.search(r"(?:execution )?error: (?:Mail got an error: )?(.*?)(?: \(-?\d+\))?$", stderr.strip())
    return found[1] if found else "Mail reported an error."


async def run_script(script: str, *args: str) -> str:
    """Run a script with arguments and return what it prints."""
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript", "-", *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(SCRIPT_SECONDS):
            output, errors = await process.communicate(script.encode())
    except TimeoutError as exc:
        raise MailError("Mail took too long to answer.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise MailError(_explain(errors.decode("utf-8", errors="replace")))
    return output.decode("utf-8", errors="replace").removesuffix("\n")


def _handle(number: str, folder: str, account: str, subject: str) -> str:
    """Name a message so that it can be found again, and so that an approval shows which it is."""
    return json.dumps([number, folder, account, subject], ensure_ascii=False)


def _parts(message: str) -> list[str]:
    try:
        parts = json.loads(message)
    except ValueError:
        parts = None
    if not isinstance(parts, list) or len(parts) != 4 or not str(parts[0]).isdigit():
        raise MailError("`message` must be copied exactly from search_mail.")
    return [str(part) for part in parts]


def _people(text: str) -> str:
    """Turn a list of addresses into records for a script."""
    found = getaddresses([line for line in text.splitlines() if line.strip()], strict=True)
    if text.strip() and (not found or any("@" not in address for _, address in found)):
        raise MailError(f"This is not a list of email addresses: {text}")
    return _RECORD.join(f"{name}{_FIELD}{address}" for name, address in found)


async def check_access() -> dict[str, Any]:
    """Ask Mail for its accounts, which makes macOS ask the user for access the first time."""
    start = time.monotonic()
    try:
        names = await run_script(ACCOUNTS)
    except MailError as exc:
        return {"ok": False, "message": str(exc)}
    accounts = [name for name in names.split(_RECORD) if name]
    if not accounts:
        return {"ok": False, "message": "Mail has no accounts. Add one in Mail first."}
    try:
        await run_script(SEARCH, "", "inbox", "", "no", "7", "20")
    except MailError as exc:
        return {"ok": False, "message": str(exc)}
    took = time.monotonic() - start
    return {
        "ok": True,
        "message": f"Working, with {', '.join(accounts)}. Listing recent mail took {took:.1f} s."
        + (" That is slow, so searches may be too." if took > 6 else ""),
    }


_MESSAGE = {"type": "string", "description": "The `message` value from search_mail, unchanged."}
_WRITE_PROPERTIES = {
    "to": {"type": "string", "description": "Addresses, separated by commas."},
    "cc": {"type": "string"},
    "bcc": {"type": "string"},
    "subject": {"type": "string"},
    "body": {"type": "string", "description": "The full text, as plain text."},
    "reply_to": {
        "type": "string",
        "description": "When replying, the `message` value of the email being answered.",
    },
}


class AppleMailProvider:
    """Tools for Apple Mail, offered only while it is the chosen mail."""

    def __init__(self, services: Services) -> None:
        self.services = services

    def _offered(self) -> bool:
        return self.services.uses_apple("mail")

    def _tool(self, name: str, description: str, properties: dict[str, Any], required: list[str],
              handler: Any, tier: SafetyTier = SafetyTier.SAFE, **extra: Any) -> Tool:
        async def run(args: dict[str, Any]) -> Any:
            try:
                return await handler(args)
            except MailError as exc:
                return {"error": str(exc)}

        return Tool(
            name=name,
            description=description,
            parameters={"type": "object", "properties": properties, "required": required},
            safety_tier=tier,
            handler=run,
            data_labels=PRIVATE_AND_UNTRUSTED,
            available=self._offered,
            **extra,
        )

    def get_tools(self) -> list[Tool]:
        return [
            self._tool(
                "search_mail",
                "List or search the user's email in Apple Mail, newest first. Matches the subject "
                "and sender, not the text.",
                {
                    "text": {"type": "string", "description": "Words in the subject or sender. Leave out to list."},
                    "folder": {"type": "string", "description": "inbox (default), sent, drafts, junk, trash, or a folder name."},
                    "account": {"type": "string", "description": "Only when two accounts have a folder of the same name."},
                    "unread_only": {"type": "boolean"},
                    "days": {"type": "integer", "description": "How far back to look. 14 to list, 365 to search, unless given."},
                    "limit": {"type": "integer", "description": "At most 50. Default 20."},
                },
                [],
                self._search,
                summary_builder=lambda args: f"Search mail for '{args.get('text', '')}'",
            ),
            self._tool(
                "read_mail",
                "Read one email in full.",
                {
                    "message": _MESSAGE,
                    "find": {"type": "string", "description": "In a long email, return the parts about these words."},
                },
                ["message"],
                self._read,
                summary_builder=lambda args: "Read an email",
            ),
            self._tool(
                "list_mail_folders", "List mail accounts and their folders, with unread counts.",
                {}, [], self._folders,
            ),
            self._tool(
                "save_mail_draft",
                "Save a draft in Apple Mail without sending it.",
                _WRITE_PROPERTIES,
                ["to", "subject", "body"],
                self._draft,
                SafetyTier.CONFIRM,
                card="draft",
                approval_scope=lambda _args: ApprovalScope(
                    "service", "save_mail_draft", "save drafts in Apple Mail"
                ),
            ),
            self._tool(
                "send_mail",
                "Send an email with Apple Mail. Use it only when the user asked to send.",
                _WRITE_PROPERTIES,
                ["to", "subject", "body"],
                self._send,
                SafetyTier.CONFIRM,
                card="send",
            ),
            self._tool(
                "move_mail",
                "Move an email to another folder, or to trash or junk.",
                {"message": _MESSAGE, "folder": {"type": "string", "description": "trash, junk, inbox or a folder name."}},
                ["message", "folder"],
                self._move,
                SafetyTier.CONFIRM,
                summary_builder=self._move_summary,
            ),
        ]

    async def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "")
        days = min(max(int(args.get("days") or (365 if text else 14)), 1), 3650)
        limit = min(max(int(args.get("limit") or 20), 1), MAX_LISTED)
        output = await run_script(
            SEARCH, text, str(args.get("folder") or "inbox"), str(args.get("account") or ""),
            "yes" if args.get("unread_only") else "no", str(days), str(limit),
        )
        total, *rows = output.split(_RECORD)
        messages = []
        for row in rows:
            number, folder, account, subject, sender, received, read, replied = row.split(_FIELD)
            messages.append(
                {
                    "from": sender, "subject": subject, "received": received,
                    "unread": read == "false", "answered": replied == "true",
                    "message": _handle(number, folder, account, subject),
                }
            )
        messages.sort(key=lambda item: str(item["received"]), reverse=True)
        result: dict[str, Any] = {"messages": messages}
        if int(total) > len(messages):
            result["note"] = f"{total} matched. Only the newest {len(messages)} are shown."
        elif not messages:
            result["note"] = f"Nothing matched in the last {days} days."
        return result

    async def _read(self, args: dict[str, Any]) -> dict[str, Any]:
        output = await run_script(READ, *_parts(args["message"]))
        subject, sender, reply_to, received, to, cc, files, body = output.split(_FIELD, 7)
        blocks = re.split(r"\n\s*\n", re.sub(r"\r\n?|\u2028", "\n", body).strip())
        text, _ = select_text(blocks, str(args.get("find") or ""), MAX_TEXT_CHARS)
        result: dict[str, Any] = {"from": sender, "subject": subject, "received": received, "to": to}
        if cc:
            result["cc"] = cc
        if reply_to and reply_to != sender:
            result["reply_to"] = reply_to
        if files:
            result["attachments"] = files.splitlines()
        if sum(len(block) + 2 for block in blocks) - 2 > len(text):
            result["note"] = "This is long, so only part is shown. Use `find` for another part."
        return {**result, "text": text}

    async def _folders(self, _args: dict[str, Any]) -> dict[str, Any]:
        output = await run_script(FOLDERS)
        folders = []
        for row in filter(None, output.split(_RECORD)):
            account, name, unread = row.split(_FIELD)
            folders.append({"account": account, "folder": name, "unread": int(unread)})
        return {"folders": folders}

    async def _write(self, action: str, args: dict[str, Any]) -> str:
        original = _parts(args["reply_to"]) if args.get("reply_to") else ["", "", "", ""]
        return await run_script(
            WRITE, action, *(_people(str(args.get(key) or "")) for key in ("to", "cc", "bcc")),
            args["subject"], args["body"], *original,
        )

    async def _draft(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._write("save", args)
        return {"ok": True, "saved": "In Mail's Drafts. It has not been sent."}

    async def _send(self, args: dict[str, Any]) -> dict[str, Any]:
        if not args["to"].strip():
            raise MailError("There is no one to send it to.")
        await self._write("send", args)
        return {"ok": True, "sent_to": args["to"]}

    async def _move(self, args: dict[str, Any]) -> dict[str, Any]:
        await run_script(MOVE, *_parts(args["message"]), args["folder"])
        return {"ok": True, "moved_to": args["folder"]}

    @staticmethod
    def _move_summary(args: dict[str, Any]) -> str:
        try:
            subject = _parts(args.get("message", ""))[3]
        except MailError:
            subject = "an email"
        return f"Move '{subject}' to {args.get('folder', '')}"
