"""Tests for how much of a chat is sent to the model."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from alfred.brain.client import SplashClient, _context_length
from alfred.brain.history import (
    MAX_HISTORY_TOKENS,
    UNKNOWN_CONTEXT_HISTORY_TOKENS,
    estimate_tokens,
    history_budget,
    select_history,
)
from alfred.config import Settings


def _chat(turns: int, chars: int = 300) -> list[dict[str, Any]]:
    return [
        {"id": str(i), "role": "user" if i % 2 == 0 else "assistant", "content": f"{i:05}" * (chars // 5)}
        for i in range(turns * 2)
    ]


def test_short_chat_is_kept_whole() -> None:
    chat = _chat(40)  # 80 messages; the old limit was 30.
    assert select_history(chat, MAX_HISTORY_TOKENS) == (chat, False)
    assert select_history([], 100) == ([], False)


def test_long_chat_is_cut_rarely_and_between_turns() -> None:
    chat, budget = _chat(400), 5_000
    starts = []
    for turns in range(1, 401):
        part = chat[: turns * 2]
        kept, omitted = select_history(part, budget)
        assert kept == part[len(part) - len(kept) :]
        assert kept[0]["role"] == "user"
        assert omitted is (len(kept) < len(part))
        assert sum(estimate_tokens(m["content"]) for m in kept) <= budget
        starts.append(len(part) - len(kept))
    # Each cut makes the model read everything again, so most turns must not move it.
    assert starts == sorted(starts)
    assert len(set(starts)) < 400 / 8


def test_tool_records_count_and_a_long_last_exchange_survives() -> None:
    chat = _chat(3)
    chat[1]["tool_records"] = [{"name": "x", "result": "r" * 9_000}]
    kept, omitted = select_history(chat, 2_000)
    assert omitted
    assert kept == chat[2:]

    chat = [*_chat(2), {"role": "user", "content": "x" * 4_500}, {"role": "assistant", "content": "ok"}]
    assert select_history(chat, 1_000) == (chat[-2:], True)
    chat[-2]["content"] = "x" * 45_000
    assert select_history(chat, 1_000) == ([], True)


def test_budget_follows_the_model() -> None:
    assert history_budget(786_432) == MAX_HISTORY_TOKENS
    assert history_budget(8_192) == 2_048
    assert history_budget(None) == UNKNOWN_CONTEXT_HISTORY_TOKENS


async def test_context_length_is_asked_once_per_server(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [
        httpx.ConnectError("offline"),
        {"data": [{"id": "other", "context_length": 1}, {"id": "m", "max_model_len": 4_096}]},
        {"data": [{"id": "n"}]},
    ]

    async def _get(_self: Any, url: str, **_kwargs: Any) -> httpx.Response:
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", _get)
    settings = Settings()
    settings.splash.model = "m"
    client = SplashClient(settings)
    assert await client.get_context_length() is None
    assert await client.get_context_length() == 4_096
    assert await client.get_context_length() == 4_096
    client.set_endpoint("http://127.0.0.1:9/v1", "n")
    await client.apply_pending_endpoint()
    assert await client.get_context_length() is None
    assert await client.get_context_length() is None
    assert replies == []
    await client.aclose()


@pytest.mark.parametrize("value", [None, 0, True, "big"])
def test_odd_context_values_are_ignored(value: Any) -> None:
    assert _context_length({"context_length": value}) is None
