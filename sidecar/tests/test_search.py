"""Web search: what is sent, what comes back, and what happens when it fails."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from alfred.brain.agent import Agent
from alfred.brain.client import ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.tools import search
from alfred.tools.registry import ToolRegistry
from alfred.user_settings import SECRET_MASK, SettingsStore

PAGES = [
    {"title": "Best  kettles", "url": "https://example.com/a", "description": "word " * 500, "position": 1},
    {"url": "https://example.com/b"},
    {"title": "Bad", "url": "javascript:alert(1)"},
]


class Service:
    """Plays Firecrawl and records each request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.body: Any = {"success": True, "data": {"web": PAGES}}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
    fake = Service()
    client = httpx.AsyncClient

    def connect(**kwargs: Any) -> httpx.AsyncClient:
        return client(**{**kwargs, "transport": httpx.MockTransport(fake)})

    monkeypatch.setattr(search.httpx, "AsyncClient", connect)
    return fake


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record browser searches instead of opening them."""
    urls: list[str] = []

    class Done:
        async def wait(self) -> int:
            return 0

    async def run(*args: str, **_kwargs: Any) -> Done:
        urls.append(args[-1])
        return Done()

    monkeypatch.setattr(search.asyncio, "create_subprocess_exec", run)
    return urls


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=str(tmp_path))


@pytest.fixture
def registry(settings: Settings) -> ToolRegistry:
    return build_tool_registry(settings, MemoryStore(settings.db_path))[0]


async def _search(registry: ToolRegistry, **args: Any) -> dict[str, Any]:
    return json.loads(await registry.execute("web_search", args))


async def test_search_works_without_a_key(
    registry: ToolRegistry, service: Service, opened: list[str]
) -> None:
    results = (await _search(registry, query="fast kettle"))["results"]
    assert [r["url"] for r in results] == ["https://example.com/a", "https://example.com/b"]
    assert results[0]["title"] == "Best kettles"
    assert len(results[0]["description"]) <= 301
    assert results[1]["title"] == "https://example.com/b"

    request = service.requests[0]
    assert str(request.url) == search.FIRECRAWL_URL
    assert "authorization" not in request.headers
    assert json.loads(request.content)["query"] == "fast kettle"
    assert not opened


async def test_a_saved_key_is_used_at_once_and_never_shown(
    registry: ToolRegistry, settings: Settings, service: Service
) -> None:
    store = SettingsStore(settings)
    store.update({"search.api_key": "fc-secret"})
    await _search(registry, query="x")
    assert service.requests[0].headers["authorization"] == "Bearer fc-secret"
    assert store.describe()["settings"]["search.api_key"]["value"] == SECRET_MASK
    assert "fc-secret" not in repr(settings)
    path = settings.user_settings_path
    assert path.stat().st_mode & 0o077 == 0
    assert "fc-secret" not in await registry.execute("read_file", {"path": str(path)})


@pytest.mark.parametrize(
    ("status", "key", "message"),
    [
        (401, "bad", "did not accept the API key"),
        (402, "k", "no credits"),
        (429, "", "without a key"),
        (429, "k", "Try again in a minute"),
        (500, "", "had a problem"),
    ],
)
async def test_failures_are_explained_without_opening_the_browser(
    registry: ToolRegistry, settings: Settings, service: Service, opened: list[str],
    status: int, key: str, message: str,
) -> None:
    settings.search.api_key = key
    service.status = status
    result = await _search(registry, query="x")
    assert message in result["error"]
    assert len(service.requests) == 1 and not opened


@pytest.mark.parametrize("body", [[], {"data": []}, {"data": {"web": [{"title": "no url"}]}}])
async def test_an_unexpected_answer_is_an_error(
    registry: ToolRegistry, service: Service, body: Any
) -> None:
    service.body = body
    assert "can't read" in (await _search(registry, query="x"))["error"]


async def test_nothing_found(registry: ToolRegistry, service: Service) -> None:
    service.body = {"success": True, "data": {}}
    assert (await _search(registry, query="x"))["results"] == []


@pytest.mark.parametrize("query", ["  ", "x" * 501])
async def test_unusable_queries_are_not_sent(
    registry: ToolRegistry, service: Service, query: str
) -> None:
    assert "error" in await _search(registry, query=query)
    assert not service.requests


@pytest.mark.parametrize("by_setting", [True, False])
async def test_browser_search_sends_nothing_to_the_service(
    registry: ToolRegistry, settings: Settings, service: Service, opened: list[str],
    by_setting: bool,
) -> None:
    if by_setting:
        settings.search.service = "browser"
        result = await _search(registry, query="alfred & macos")
    else:
        result = await _search(registry, query="alfred & macos", in_browser=True)
    assert opened == ["https://duckduckgo.com/?q=alfred+%26+macos"]
    assert "not seen" in result["note"]
    assert not service.requests


async def test_results_are_outside_content_and_are_not_saved(
    registry: ToolRegistry, settings: Settings, service: Service
) -> None:
    memory = registry.audit_logger.memory
    session = memory.create_session()
    output = await registry.execute("web_search", {"query": "x"}, session_id=session)
    assert memory.get_data_labels(session) == {"untrusted"}

    agent = Agent(None, memory, settings, registry=registry)  # type: ignore[arg-type]
    call = ToolCallRequest(id="1", name="web_search", arguments_json='{"query": "kettle"}')
    record = agent._record_tool(call, output)
    assert record["arguments"] == {"query": "kettle"}
    assert "example.com" not in json.dumps(record) and "source" not in record
    failed = agent._record_tool(call, '{"error": "limit reached"}')
    assert "limit reached" in failed["result"]
