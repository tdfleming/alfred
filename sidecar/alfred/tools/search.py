"""Web search, with results returned to Alfred or shown in the user's browser."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote_plus, urlsplit

import httpx

from alfred.config import Settings
from alfred.tools.approvals import UNTRUSTED
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/search"
BROWSER_URL = "https://duckduckgo.com/?q="
MAX_RESULTS = 8
# Firecrawl's limit.
MAX_QUERY_CHARS = 500
SEARCH_SECONDS = 20.0
# Firecrawl describes each page with up to 4,000 characters, far more than is needed to choose one.
_MAX_DESCRIPTION_CHARS = 300

_SUGGEST_BROWSER = (
    "Tell the user, and do not show the search in their browser unless they say so."
)


class SearchError(Exception):
    """A search failed, for a reason the model can pass on."""


def _failure(status: int, has_key: bool) -> str:
    if status == 401:
        return "Firecrawl did not accept the API key. It can be changed in Settings, under Search."
    if status == 402:
        return "The Firecrawl account has no credits left."
    if status == 429:
        if has_key:
            return "Firecrawl's search limit was reached. Try again in a minute."
        return (
            "The daily limit for searching without a key was reached. A free Firecrawl key, added "
            "in Settings under Search, raises it."
        )
    return f"The search service had a problem ({status})."


async def search_firecrawl(
    query: str, api_key: str = "", *, transport: httpx.AsyncBaseTransport | None = None
) -> list[dict[str, str]]:
    """Return the title, address and short description of matching pages."""
    # Firecrawl allows some searches without a key, but only if the header is left out.
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    body = {"query": query, "limit": MAX_RESULTS, "sources": ["web"], "highlights": False}
    try:
        async with httpx.AsyncClient(timeout=SEARCH_SECONDS, transport=transport) as client:
            response = await client.post(FIRECRAWL_URL, json=body, headers=headers)
    except httpx.TimeoutException as exc:
        raise SearchError("The search service took too long to respond.") from exc
    except httpx.HTTPError as exc:
        raise SearchError("The search service could not be reached.") from exc
    if response.status_code != 200:
        raise SearchError(_failure(response.status_code, bool(api_key)))
    try:
        found = response.json()["data"].get("web") or []
        results = []
        for item in found:
            url = str(item["url"])
            if urlsplit(url).scheme not in ("http", "https"):
                continue
            description = " ".join(str(item.get("description") or "").split())
            if len(description) > _MAX_DESCRIPTION_CHARS:
                description = description[:_MAX_DESCRIPTION_CHARS].rstrip() + "…"
            title = " ".join(str(item.get("title") or url).split())[:200]
            results.append({"title": title, "url": url, "description": description})
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SearchError("The search service sent an answer Alfred can't read.") from exc
    return results


async def _open_in_browser(query: str) -> dict[str, Any]:
    url = f"{BROWSER_URL}{quote_plus(query)}"
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/open", url, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    if await process.wait() != 0:
        return {"error": "The browser could not be opened."}
    return {
        "ok": True,
        "opened_in_browser": url,
        "note": "The results are on the user's screen only. You have not seen them.",
    }


class SearchToolProvider:
    """Provides web search, using the service chosen in settings."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="web_search",
                description=(
                    "Search the web, or open a search in the user's browser with in_browser. Returns "
                    "titles, addresses and short descriptions. Read the most useful pages with "
                    "read_page before answering from them."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to search for."},
                        "in_browser": {
                            "type": "boolean",
                            "description": (
                                "Show the results in the user's browser instead of returning "
                                "them. Only if the user asks for that."
                            ),
                        },
                    },
                    "required": ["query"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._web_search,
                data_labels=frozenset({UNTRUSTED}),
                keep_result=False,
                sends_out=lambda _args, _text: True,
                summary_builder=lambda args: f"Web search for '{args.get('query', '')}'",
            ),
        ]

    async def _web_search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args["query"]).strip()
        if not query or len(query) > MAX_QUERY_CHARS:
            return {"error": f"The query must have 1 to {MAX_QUERY_CHARS} characters."}
        search = self.settings.search
        if args.get("in_browser") or search.service == "browser":
            return await _open_in_browser(query)
        try:
            results = await search_firecrawl(query, search.api_key)
        except SearchError as exc:
            return {"error": f"{exc} {_SUGGEST_BROWSER}", "status": "search_failed"}
        if not results:
            return {"results": [], "note": "Nothing was found. Different words may help."}
        return {"results": results}
