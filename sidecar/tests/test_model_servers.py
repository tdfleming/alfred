"""Tests that Alfred works with OpenAI-compatible servers that behave differently."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from alfred.brain.agent import Agent
from alfred.brain.client import (
    LLMClient,
    LLMStatus,
    VisionUnsupportedError,
    closest_effort,
    find_model,
)
from alfred.brain.memory import MemoryStore
from alfred.config import Settings, load_settings
from alfred.server import create_app
from alfred.server.settings_routes import check_model_server
from alfred.user_settings import SECRET_MASK, SettingsError, SettingsStore


class _Server:
    """A small model server whose strictness each test can choose."""

    def __init__(self) -> None:
        self.key = ""
        self.rejected_efforts: set[str] = set()
        self.failure: tuple[int, str] | None = None
        self.model: dict[str, Any] = {"id": "m"}
        self.chats: list[dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def _send(self, code: int, body: str, kind: str = "application/json") -> None:
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _error(self, code: int, message: str) -> None:
                self._send(code, json.dumps({"error": {"message": message}}))

            def _allowed(self) -> bool:
                if outer.key and self.headers.get("Authorization") != f"Bearer {outer.key}":
                    self._error(401, "bad key")
                    return False
                return True

            def do_GET(self) -> None:
                if self._allowed():
                    self._send(200, json.dumps({"object": "list", "data": [outer.model]}))

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not self._allowed():
                    return
                outer.chats.append(body)
                if outer.failure is not None:
                    self._error(*outer.failure)
                elif body.get("reasoning_effort") in outer.rejected_efforts:
                    self._error(400, "reasoning_effort is not supported")
                elif body.get("stream"):
                    chunk = {
                        "id": "1",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "m",
                        "choices": [{"index": 0, "delta": {"content": "Hi."}, "finish_reason": "stop"}],
                    }
                    self._send(
                        200, f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", "text/event-stream"
                    )
                else:
                    message = {"role": "assistant", "content": "A cat."}
                    self._send(
                        200,
                        json.dumps({"id": "1", "choices": [{"index": 0, "message": message}]}),
                    )

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}/v1"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    @property
    def efforts(self) -> list[str | None]:
        return [chat.get("reasoning_effort") for chat in self.chats]

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def server() -> Iterator[_Server]:
    running = _Server()
    yield running
    running.close()


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ALFRED_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALFRED_LLM_URL", raising=False)
    monkeypatch.delenv("ALFRED_SPLASH_URL", raising=False)
    monkeypatch.delenv("ALFRED_MODEL", raising=False)
    return tmp_path


def _agent(tmp_path: Path, server: _Server, *, key: str = "") -> Agent:
    settings = Settings(data_dir=str(tmp_path))
    settings.llm.base_url = server.url
    settings.llm.model = "m"
    settings.llm.api_key = key
    return Agent(LLMClient(settings), MemoryStore(settings.db_path), settings)


async def test_strict_server_with_a_key_works_and_is_probed_once(
    tmp_path: Path, server: _Server
) -> None:
    server.key = "secret"
    server.rejected_efforts = {"low"}
    agent = _agent(tmp_path, server, key="secret")
    assert await agent.run_turn("Hello") == "Hi."
    assert await agent.run_turn("Hello") == "Hi."
    assert server.efforts == ["low", None, None]
    await agent.client.aclose()


async def test_extra_high_effort_falls_back_to_high(tmp_path: Path, server: _Server) -> None:
    server.rejected_efforts = {"xhigh"}
    agent = _agent(tmp_path, server)
    agent.set_effort_mode("xhigh")
    assert await agent.run_turn("Hello") == "Hi."
    assert await agent.run_turn("Hello") == "Hi."
    assert server.efforts == ["xhigh", "high", "high"]
    await agent.client.aclose()


async def test_reported_efforts_are_used(tmp_path: Path, server: _Server) -> None:
    server.model = {"id": "m", "reasoning": {"efforts": ["low", "medium", "high"]}}
    agent = _agent(tmp_path, server)
    agent.set_effort_mode("xhigh")
    await agent.run_turn("Hello")
    assert server.efforts == ["high"]
    await agent.client.aclose()


async def test_an_unrelated_refusal_does_not_disable_effort(
    tmp_path: Path, server: _Server
) -> None:
    agent = _agent(tmp_path, server)
    server.failure = (400, "the prompt is too long")
    reply = await agent.run_turn("Hello")
    assert "refused the request (400)" in reply and "too long" in reply
    server.failure = None
    server.chats.clear()
    assert await agent.run_turn("Hello") == "Hi."
    assert server.efforts == ["low"]
    await agent.client.aclose()


@pytest.mark.parametrize(
    ("code", "expected"),
    [(401, "API key"), (404, "could not find the model"), (503, "had a problem (503)")],
)
async def test_server_errors_are_not_reported_as_offline(
    tmp_path: Path, server: _Server, code: int, expected: str
) -> None:
    server.failure = (code, "no")
    agent = _agent(tmp_path, server)
    assert expected in await agent.run_turn("Hello")
    await agent.client.aclose()


async def test_health_reports_what_is_wrong(tmp_path: Path, server: _Server) -> None:
    client = _agent(tmp_path, server).client
    status = await client.check_health()
    assert (status.online, status.problem, status.vision) == (True, None, None)

    server.model = {"id": "other", "vision": True}
    status = await client.check_health()
    assert (status.online, status.problem, status.model) == (True, "model_not_found", "m")
    assert status.vision is None and "other" in (status.error or "")

    server.key = "secret"
    status = await client.check_health()
    assert (status.online, status.problem) == (False, "key_rejected")
    await client.aclose()


async def test_overrides_fill_in_what_the_server_leaves_out(
    tmp_path: Path, server: _Server
) -> None:
    client = _agent(tmp_path, server).client
    client.settings.llm.vision = "unsupported"
    client.settings.llm.context_length = 8_192
    assert await client.get_context_length() == 8_192
    with pytest.raises(VisionUnsupportedError):
        await client.complete_vision("What is this?", [b"jpeg"])
    client.settings.llm.vision = "supported"
    assert (await client.check_health()).vision is True
    assert await client.complete_vision("What is this?", [b"jpeg"]) == "A cat."
    await client.aclose()


def test_closest_effort() -> None:
    assert closest_effort("xhigh", []) == "xhigh"
    assert closest_effort("low", ["medium", "high"]) == "medium"
    assert closest_effort("high", ["medium", "xhigh"]) == "medium"
    assert closest_effort("low", ["none"]) == "low"


def test_ollama_latest_tag_is_implied() -> None:
    assert find_model([{"id": "qwen:latest"}], "qwen") == {"id": "qwen:latest"}
    assert find_model([{"id": "qwen:8b"}], "qwen") is None


def test_saved_key_is_used_but_never_returned(data_dir: Path, server: _Server) -> None:
    settings = load_settings()
    client = LLMClient(settings)
    http = TestClient(create_app(settings, "t", start_voice=False, client=client))
    headers = {"Authorization": "Bearer t"}
    server.key = "secret-value"
    changes = {"llm.base_url": server.url, "llm.api_key": "secret-value"}
    response = http.patch("/api/settings", headers=headers, json={"settings": changes})
    assert client.api_key == "secret-value"
    assert "secret-value" not in response.text and "secret-value" not in repr(settings)
    assert response.json()["settings"]["llm.api_key"]["value"] == SECRET_MASK

    def check(**key: str) -> dict[str, Any]:
        body = {"base_url": server.url, "model": "m", **key}
        return http.post("/api/settings/test-model", headers=headers, json=body).json()

    assert check()["ok"] and check(api_key=SECRET_MASK)["ok"]
    assert "did not accept" in check(api_key="wrong")["message"]
    assert "requires an API key" in check(api_key="")["message"]

    with pytest.raises(SettingsError):
        SettingsStore(load_settings()).update({"llm.api_key": SECRET_MASK + "x"})
    http.patch("/api/settings", headers=headers, json={"settings": {"llm.api_key": ""}})
    assert "llm.api_key" not in json.loads((data_dir / "settings.json").read_text())


@pytest.mark.parametrize("source", ["environment", "file", "settings"])
@pytest.mark.parametrize("url", ["https://api.example.com/v1", "http://192.168.1.20:8001/v1"])
def test_server_may_be_anywhere(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, source: str, url: str
) -> None:
    config = data_dir / "config.yaml"
    config.write_text(json.dumps({"llm": {"base_url": url}} if source == "file" else {}))
    if source == "environment":
        monkeypatch.setenv("ALFRED_LLM_URL", url)
    elif source == "settings":
        SettingsStore(load_settings(config)).update({"llm.base_url": url})
    assert load_settings(config).llm.base_url == url


def test_malformed_address_in_the_environment_is_explained(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALFRED_LLM_URL", "api.example.com/v1")
    with pytest.raises(ValueError, match="model server address must be"):
        load_settings()


def test_saved_key_is_never_sent_to_another_server(data_dir: Path, server: _Server) -> None:
    settings = load_settings()
    client = LLMClient(settings)
    http = TestClient(create_app(settings, "t", start_voice=False, client=client))
    headers = {"Authorization": "Bearer t"}

    def save(**changes: Any) -> None:
        body = {"settings": {f"llm.{key}": value for key, value in changes.items()}}
        assert http.patch("/api/settings", headers=headers, json=body).status_code == 200

    save(base_url="https://api.example.com/v1", api_key="secret")
    save(base_url="https://api.example.com:443/v2")
    assert client.api_key == "secret"

    # The server accepts only this key, so success would mean it had been sent.
    server.key = "secret"
    body = {"base_url": server.url, "model": "m", "api_key": SECRET_MASK}
    result = http.post("/api/settings/test-model", headers=headers, json=body).json()
    assert "requires an API key" in result["message"]

    save(base_url=server.url)
    assert client.api_key == settings.llm.api_key == ""
    save(base_url="https://other.example.com/v1", api_key="new")
    assert client.api_key == "new"
    save(base_url=None)
    assert client.api_key == ""


async def test_connection_check_handles_malformed_lists() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"data": [1]}))
    result = await check_model_server("http://127.0.0.1:1/v1", "m", transport=transport)
    assert "not a compatible" in result["message"]


def test_status_defaults_to_unknown_vision() -> None:
    assert LLMStatus(online=True, model="m").vision is None
