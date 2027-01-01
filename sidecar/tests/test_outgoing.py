"""Reading and changing a message before it is sent."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.memory import MemoryStore
from alfred.cli import _visible
from alfred.config import Settings
from alfred.server.api import create_app
from alfred.tools.outgoing import InvalidEdit, OutgoingMessage, describe_message, sends_message
from alfred.tools.registry import Tool, ToolRegistry
from alfred.tools.safety import (
    AuditLogger,
    ConfirmationManager,
    ConfirmRequest,
    SafetyGuard,
    SafetyTier,
    confirmation_speech,
)
from alfred.voice.pipeline import VoicePipeline, VoiceState
from tests.test_voice_pipeline import _FakeAudioIO, _FakeSTT, _feed_utterance

EMAIL = {
    "track_opens": True,
    "body": "Hi Dana,\n\n  Thursday works.\n\nSam",
    "subject": "Thursday",
    "to": ["Reyes, Dana <dana@example.com>"],
    "attachments": [{"path": "/Users/sam/plan.pdf"}],
}


class Sender:
    """A mail tool whose approval card is answered by `reply`."""

    def __init__(self, folder: Path, **tool: Any) -> None:
        settings = Settings(data_dir=str(folder))
        self.memory = MemoryStore(settings.db_path)
        guard = SafetyGuard(settings)
        self.manager = ConfirmationManager(timeout_seconds=5.0, on_request=self._answer)
        self.registry = ToolRegistry(
            guard, self.manager, AuditLogger(settings.actions_log_path, self.memory, guard)
        )
        self.sent: list[dict[str, Any]] = []
        self.requests: list[ConfirmRequest] = []
        self.reply: dict[str, Any] = {"approved": True}
        self.result: Any = "Message sent."
        self.registry.register_tool(
            Tool(
                name="send_email",
                description="Send",
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.CONFIRM,
                handler=self._send,
                allow_unknown_args=True,
                sends_message=True,
                **tool,
            )
        )

    def _send(self, args: dict[str, Any]) -> Any:
        self.sent.append(args)
        return self.result

    def _answer(self, request: ConfirmRequest) -> None:
        self.requests.append(request)
        self.manager.resolve(request.request_id, **self.reply)

    async def send(self, args: dict[str, Any]) -> str:
        return await self.registry.execute("send_email", args)

    @property
    def message(self) -> OutgoingMessage:
        message = self.requests[-1].message
        assert message is not None
        return message


@pytest.fixture
def sender(tmp_path: Path) -> Sender:
    return Sender(tmp_path)


@pytest.mark.parametrize(
    ("name", "sends"),
    [
        ("send_email", True), ("sendEmail", True), ("email.reply", True), ("reply_all", True),
        ("forward-message", True), ("send_draft", True), ("post_message", True),
        ("create_draft", False), ("draft_reply", False), ("create_reply_draft", False),
        ("list_emails", False), ("search_sent", False), ("resend_settings", False),
        ("cancel_send", False), ("delete_post", False), ("get_reply", False),
        ("send_delete_notice", True), ("respond_to_invitation", True),
    ],
)
def test_sending_tools_are_recognized(name: str, sends: bool) -> None:
    assert sends_message(name) is sends


async def test_the_card_shows_exactly_what_is_sent(sender: Sender) -> None:
    assert await sender.send(EMAIL) == "Message sent."
    assert sender.sent == [EMAIL]
    request = sender.requests[0]
    assert request.needs_review
    assert request.expires_at - time.time() > 500
    shown = {field.label: field for field in sender.message.fields}
    assert list(shown) == ["To", "Subject", "Attachments", "Message", "track_opens"]
    assert shown["To"].value == "Reyes, Dana <dana@example.com>"
    assert shown["Message"].value == EMAIL["body"]
    assert "plan.pdf" in shown["Attachments"].value and not shown["Attachments"].editable
    assert request.summary == "Send to Reyes, Dana <dana@example.com>: Thursday"


async def test_changes_are_sent_and_reported(sender: Sender) -> None:
    sender.reply["edits"] = {
        "body": "Friday instead.",
        "to": "Reyes, Dana <dana@example.com>\n lee@example.com \n",
    }
    result = json.loads(await sender.send(EMAIL))
    expected = {"body": "Friday instead.",
                "to": ["Reyes, Dana <dana@example.com>", "lee@example.com"]}
    assert sender.sent == [{**EMAIL, **expected}]
    assert result["changed_by_user"] == expected
    assert result["result"] == "Message sent."
    log = sender.memory.list_actions(limit=1)[0]
    assert log.decision.endswith(":edited")
    assert "Friday instead." in str(log)


async def test_an_error_after_a_change_is_still_an_error(sender: Sender) -> None:
    sender.reply["edits"] = {"body": "Friday."}
    sender.result = json.dumps({"error": "Mailbox full", "is_error": True})
    result = json.loads(await sender.send(EMAIL))
    assert result["error"] == "Mailbox full" and "changed_by_user" in result
    # Nothing was sent, so the address is still new.
    await sender.send(EMAIL)
    assert "First time" in sender.message.warnings[0]


async def test_changes_pass_the_same_checks(tmp_path: Path) -> None:
    sender = Sender(
        tmp_path, pre_check=lambda args: "Not that one" if "evil" in str(args["to"]) else None
    )
    loop_errors: list[str] = []

    def answer(request: ConfirmRequest) -> None:
        for edits in ({"to": "evil@example.com"}, {"to": " \n"}, {"attachments": "x"}, {"new": "x"}):
            with pytest.raises(InvalidEdit) as refused:
                sender.manager.resolve(request.request_id, True, edits=edits)
            loop_errors.append(str(refused.value))
        sender.manager.resolve(request.request_id, True)

    sender.manager.on_request = answer
    await sender.send(EMAIL)
    assert loop_errors == ["Not that one", "Add at least one recipient.",
                           "attachments can't be changed here.", "new can't be changed here."]
    assert sender.sent == [EMAIL]


async def test_denied_messages_are_not_sent(sender: Sender) -> None:
    sender.reply = {"approved": False, "edits": {"body": "x"}}
    assert json.loads(await sender.send(EMAIL))["status"] == "denied"
    assert sender.sent == []


async def test_new_recipients_stand_out_until_written_to(sender: Sender) -> None:
    await sender.send(EMAIL)
    assert any("First time sending to dana@example.com" in w for w in sender.message.warnings)
    await sender.send({**EMAIL, "to": "DANA@example.com, lee@example.com"})
    assert any("First time sending to lee@example.com through" in w for w in sender.message.warnings)
    await sender.send(EMAIL)
    assert sender.message.warnings == []
    sender.reply = {"approved": False}
    await sender.send({**EMAIL, "to": "new@example.com"})
    await sender.send({**EMAIL, "to": "new@example.com"})
    assert "new@example.com" in sender.message.warnings[0]


def _warnings(args: dict[str, Any]) -> str:
    return " ".join(
        describe_message(args, known={"a@b.co"}, has_secret=lambda text: "sk-" in text).warnings
    )


def test_warnings() -> None:
    plain = {"to": "a@b.co", "body": "Hi"}
    assert _warnings(plain) == ""
    assert "can't be shown" in _warnings({"draft_id": "d1", "to": "a@b.co"})
    assert "decides who" in _warnings({"message_id": "m1", "body": "Hi"})
    assert "decides who" in _warnings({**plain, "to": ""})
    assert "password" in _warnings({**plain, "body": "sk-123"})
    assert "hidden characters" in _warnings({**plain, "to": "a@b.co\u202e"})
    secret = describe_message({**plain, "body": "sk-123"}, known=set(), has_secret=lambda _t: True)
    assert "sk-123" in [field.value for field in secret.fields]


async def test_voice_cannot_approve_what_must_be_read(tmp_path: Path) -> None:
    sender = Sender(tmp_path)
    sender.manager.on_request = None
    spoken: list[str] = []
    decided: list[bool] = []

    def decide(request_id: str, approved: bool, source: str) -> None:
        decided.append(approved)
        sender.manager.resolve(request_id, approved, source)

    pipeline = VoicePipeline(
        Settings(), _FakeAudioIO(), stt=_FakeSTT(["allow", "deny"]), tts=None,
        on_confirm_decision=decide,
        on_event=lambda _kind, payload: spoken.append(str(payload.get("prompt", ""))),
    )
    task = asyncio.create_task(sender.send(EMAIL))
    await asyncio.sleep(0.05)
    (entry,) = sender.manager._pending.values()
    speech = confirmation_speech(entry.request)
    assert "Dana" in speech and "screen" in speech and "allow" not in speech

    # Refused by the manager too, whatever the voice code does.
    assert not sender.manager.resolve(entry.request.request_id, True, "voice")
    await pipeline.start()
    try:
        await pipeline.enter_confirmation(entry.request.request_id, speech, can_approve=False)
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert decided == [] and any("on the screen" in text for text in spoken)
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert decided == [False]
    finally:
        await pipeline.stop()
    assert json.loads(await task)["status"] == "denied"
    assert sender.sent == []


def test_confirm_route_takes_changes(tmp_path: Path) -> None:
    sender = Sender(tmp_path)
    sender.manager.on_request = None
    app = create_app(
        Settings(data_dir=str(tmp_path / "app")), auth_token="t", start_voice=False,
        memory=sender.memory, confirm_mgr=sender.manager,
    )
    with TestClient(app) as client:
        assert client.portal is not None
        pending = client.portal.start_task_soon(sender.send, EMAIL)
        while not sender.manager._pending:
            time.sleep(0.01)
        (request_id,) = sender.manager._pending

        def answer(edits: dict[str, str]) -> Any:
            return client.post(
                "/api/confirm", headers={"Authorization": "Bearer t"},
                json={"request_id": request_id, "approved": True, "edits": edits},
            )

        refused = answer({"to": ""})
        assert refused.status_code == 422
        assert refused.json()["detail"] == "Add at least one recipient."
        assert answer({"subject": "Friday"}).json()["resolved"] is True
        pending.result(timeout=5)
    assert sender.sent == [{**EMAIL, "subject": "Friday"}]


def test_terminal_output_cannot_hide_anything() -> None:
    assert _visible("a\x1b[2K\rb\u202ec\n") == "a\ufffd[2K\ufffdb\ufffdc\n"
