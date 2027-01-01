"""Reading public web pages and PDFs, without a browser and without signing in to anything."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from alfred.config import Settings
from alfred.tools.approvals import UNTRUSTED, typed_by_user
from alfred.tools.browser import BrowserError, render
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier

MAX_DOWNLOAD_BYTES = 10_000_000
DOWNLOAD_SECONDS = 15.0
# For each of a site's addresses, so that one that doesn't answer leaves time for the next.
CONNECT_SECONDS = 5.0
EXTRACT_SECONDS = 20.0
MAX_REDIRECTS = 5
# The local model reads this in about two seconds.
MAX_TEXT_CHARS = 20_000
MAX_HEADINGS = 60
# With less text than this and no line as long as a sentence, a page that runs scripts has
# probably sent only its menus.
_SHORT_PAGE_CHARS = 1_000
_SENTENCE_CHARS = 60
# A longer page than this has content, even if it also mentions JavaScript.
_MAX_NOTICE_CHARS = 1_000
_NEEDS_SCRIPT_RE = re.compile(
    r"javascript is (?:disabled|not available|required)|(?:enable|requires?|turn on) javascript",
    re.IGNORECASE,
)

# Says plainly that this is a program, and nothing about the user.
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Alfred)",
    "Accept": "text/html,application/xhtml+xml,application/pdf,text/plain;q=0.9,text/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_EXTRACTOR = Path(__file__).with_name("extract.py")
_SUGGEST_BROWSER = "Tell the user, and do not open it in their browser unless they say so."


class PageError(Exception):
    """A page could not be read, for a reason the model can pass on."""

    def __init__(self, message: str, status: str = "error") -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Download:
    """A file from the web, and where it finally came from."""

    url: str
    kind: str
    charset: str
    body: bytes


def _is_public(address: str) -> bool:
    """Return whether an address is on the public internet, not this Mac or a private network."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # These forms carry an IPv4 address, which is where the connection would really go.
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return _is_public(str(inner))
        if ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _is_nearby(address: str, port: int) -> bool:
    """Return whether a public address belongs to this Mac or its own network.

    Home networks with IPv6 give every device a public address. Choosing a route for a UDP
    socket reveals this Mac's address on that network, and sends nothing.
    """
    ip = ipaddress.ip_address(address)
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect((address, port))
        own = probe.getsockname()[0].split("%")[0]
    network = ipaddress.ip_network(f"{own}/{48 if ip.version == 6 else 24}", strict=False)
    return ip in network


async def _resolve_public(host: str, port: int) -> list[str]:
    """Look up a host, refusing it if any of its addresses is not public."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except (OSError, UnicodeError) as exc:
        raise PageError(f"The site {host} could not be found.") from exc
    reachable: list[str] = []
    for address in dict.fromkeys(str(info[4][0]) for info in found):
        private = not _is_public(address)
        if not private:
            try:
                private = _is_nearby(address, port)
            except OSError:
                continue  # No route, for example IPv6 on a network without it.
        if private:
            raise PageError(
                "Only public web pages can be read. This address is on this Mac or a private "
                "network.",
                "blocked",
            )
        reachable.append(address)
    if not reachable:
        raise PageError(f"The site {host} could not be reached.")
    return reachable


def _parse_url(raw: str) -> httpx.URL:
    try:
        url = httpx.URL(raw.strip())
    except (httpx.InvalidURL, UnicodeError) as exc:
        raise PageError("That is not a valid web address.") from exc
    if url.scheme not in ("http", "https") or not url.host:
        raise PageError("Only http:// and https:// addresses can be read.")
    if url.userinfo:
        raise PageError("Addresses that contain a username or password cannot be read.")
    return url.copy_with(fragment=None)


def _document_kind(content_type: str, body: bytes) -> str:
    """Classify a download as html, pdf or text, or raise if Alfred doesn't read that type."""
    mime = content_type.split(";")[0].strip().lower()
    if body[:1024].lstrip().startswith(b"%PDF-"):
        return "pdf"
    if mime in ("text/html", "application/xhtml+xml"):
        return "html"
    if not mime:
        return "html" if b"<html" in body[:2048].lower() else "text"
    if mime.startswith("text/"):
        return "text"
    raise PageError(f"This is a file Alfred can't read ({mime}), not a web page or PDF.")


def _check_status(response: httpx.Response) -> None:
    code = response.status_code
    if code in (401, 402, 403, 406, 429, 451, 503):
        raise PageError(f"The site refused to show this page ({code}). {_SUGGEST_BROWSER}", "refused")
    if code in (404, 410):
        raise PageError(f"There is no page at this address ({code}).", "not_found")
    if code != 200:
        raise PageError(f"The site answered with an error ({code}).")


async def _read_body(response: httpx.Response) -> bytes:
    if response.headers.get("content-encoding", "identity").lower() not in (
        "identity", "gzip", "x-gzip", "deflate",
    ):
        raise PageError("The site sent the page in a form Alfred can't read.")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > MAX_DOWNLOAD_BYTES:
            raise PageError(f"This is larger than {MAX_DOWNLOAD_BYTES // 1_000_000} MB.")
    return bytes(body)


async def _request(client: httpx.AsyncClient, url: httpx.URL) -> httpx.Response:
    """Start a request to an address that has been checked, keeping the site's name for TLS."""
    port = url.port or (443 if url.scheme == "https" else 80)
    for address in await _resolve_public(url.host, port):
        request = client.build_request(
            "GET",
            # Naming the address here means the host can't be looked up again with a new answer.
            url.copy_with(host=address),
            headers={"Host": url.netloc.decode("ascii")},
            extensions={"sni_hostname": url.raw_host.decode("ascii").strip("[]")},
        )
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            failure = exc
    if "CERTIFICATE" in str(failure).upper():
        raise PageError("The site's security certificate is not valid.") from failure
    raise PageError("The site could not be reached.") from failure


async def download(raw_url: str) -> Download:
    """Fetch one public page, checking the address again at every redirect."""
    url = _parse_url(raw_url)
    try:
        # A proxy would look up the host itself, so proxy settings are ignored. Each hop gets a
        # new client, so that no cookie is ever sent back.
        async with asyncio.timeout(DOWNLOAD_SECONDS):
            for _hop in range(MAX_REDIRECTS + 1):
                async with httpx.AsyncClient(
                    headers=_HEADERS,
                    trust_env=False,
                    timeout=httpx.Timeout(DOWNLOAD_SECONDS, connect=CONNECT_SECONDS),
                ) as client:
                    response = await _request(client, url)
                    try:
                        location = response.headers.get("location")
                        if response.status_code in (301, 302, 303, 307, 308) and location:
                            url = _parse_url(str(url.join(location)))
                            continue
                        _check_status(response)
                        body = await _read_body(response)
                    finally:
                        await response.aclose()
                    content_type = response.headers.get("content-type", "")
                    return Download(
                        str(url),
                        _document_kind(content_type, body),
                        response.charset_encoding or "",
                        body,
                    )
            raise PageError("The page redirected too many times.")
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise PageError("The site took too long to respond.") from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise PageError("The page could not be downloaded.") from exc


async def _extract(page: Download) -> dict[str, Any]:
    """Run the extractor in its own process, stopping it if it takes too long."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(_EXTRACTOR), page.kind, page.charset,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={},
    )
    try:
        async with asyncio.timeout(EXTRACT_SECONDS):
            output, _ = await process.communicate(page.body)
    except TimeoutError as exc:
        raise PageError("The page was too complicated to read.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise PageError("The page could not be read.")
    return json.loads(output)


def _headings(text: str) -> Iterator[str]:
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} \S", line):
            yield line


def _terms(text: str) -> set[str]:
    """Return the words of a text, without plural endings."""
    return {word.removesuffix("s") for word in re.findall(r"\w{2,}", text.casefold())}


def select_text(blocks: list[str], find: str, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    """Return the text that fits, and whether it came from searching for `find`.

    Blocks are paragraphs, or the pages of a PDF. Those with the most words of `find` are kept
    with the ones around them, in their original order.
    """
    whole = "\n\n".join(blocks)
    if len(whole) <= limit:
        return whole, False
    wanted = _terms(find)
    scores: list[int] = []
    heading: set[str] = set()
    for block in blocks:
        if re.match(r"#{1,6} \S", block):
            heading = _terms(block) & wanted
        scores.append(len((_terms(block) & wanted) | heading))
    if not any(scores):
        return whole[:limit], False

    chosen: dict[int, str] = {}
    space = limit
    for best in sorted(range(len(blocks)), key=lambda i: -scores[i]):
        if scores[best] * 2 <= max(scores) or space <= 0:
            break
        for index in (best, best - 1, best + 1):
            if 0 <= index < len(blocks) and index not in chosen and space > 0:
                chosen[index] = blocks[index][:space]
                space -= len(chosen[index]) + 10
    parts: list[str] = []
    previous = -1
    for index in sorted(chosen):
        if index != previous + 1:
            parts.append("[…]")
        parts.append(chosen[index])
        previous = index
    return "\n\n".join(parts), True


def _seems_unfinished(text: str) -> bool:
    """Return whether a page that runs scripts has probably shown only its menus."""
    longest = max(map(len, text.splitlines()), default=0)
    return len(text) < _SHORT_PAGE_CHARS and longest < _SENTENCE_CHARS


def _asks_for_browser(text: str) -> bool:
    return not text or (len(text) < _MAX_NOTICE_CHARS and bool(_NEEDS_SCRIPT_RE.search(text)))


async def read_page(url: str, find: str = "", *, run_scripts: bool = False) -> dict[str, Any]:
    """Return the readable text of a public page or PDF.

    With `run_scripts`, a page that shows too little without its scripts is loaded in WebKit.
    """
    page = await download(url)
    title = date = note = ""
    address = page.url
    if page.kind == "text":
        try:
            text = page.body.decode(page.charset or "utf-8", errors="replace")
        except LookupError:
            text = page.body.decode("utf-8", errors="replace")
        blocks = re.split(r"\n\s*\n", text.strip())
    else:
        content = await _extract(page)
        if problem := content.get("error"):
            reason = "needs a password" if problem == "locked" else "is damaged"
            raise PageError(f"This PDF {reason}.")
        title, date = content["title"], content.get("date", "")
        if page.kind == "pdf":
            blocks = [
                f"[Page {number}]\n{text}"
                for number, text in enumerate(content["pages"], start=1)
                if text
            ]
            if not blocks:
                raise PageError(f"This PDF has no text, so it may be a scan. {_SUGGEST_BROWSER}")
        else:
            text = content["text"].strip()
            has_script = content["has_script"]
            if run_scripts and has_script and (_asks_for_browser(text) or _seems_unfinished(text)):
                try:
                    rendered = await render(page.url, _resolve_public)
                except BrowserError:
                    pass  # Carry on with what there is.
                else:
                    if len(rendered.text) > len(text):
                        text = rendered.text
                        # Scripts may add to the address of the same page, which is no use in a link.
                        if rendered.url.split("?")[0].split("#")[0] != page.url.split("?")[0]:
                            address = rendered.url
                        title = rendered.title or title
            if _asks_for_browser(text) and (text or has_script):
                raise PageError(
                    f"This page needs a browser to show its content. {_SUGGEST_BROWSER}",
                    "needs_browser",
                )
            if has_script and _seems_unfinished(text):
                note = (
                    "Only scraps such as menus were found, so the page's real content is probably "
                    "missing. Unless the answer is plainly here, tell the user that the page could "
                    "not be read properly without a browser. Do not fill the gaps from memory, or open "
                    "the page in their browser unless they say so."
                )
            blocks = re.split(r"\n\s*\n", text)
    if not any(block.strip() for block in blocks):
        raise PageError("No readable text was found at this address.")

    text, searched = select_text(blocks, find)
    # The title and address come first, because only the start is remembered in later turns.
    result: dict[str, Any] = {"title": title[:300] or address, "url": address}
    if date:
        result["date"] = date
    total = sum(len(block) + 2 for block in blocks) - 2
    if total > MAX_TEXT_CHARS:
        shown = f"parts about '{find}'" if searched else "the beginning"
        note = (
            f"This is a long document ({total:,} characters), so only {shown} "
            f"{'are' if searched else 'is'} shown. Use `find` for another part."
        )
        if find and not searched:
            note = f"Nothing matched '{find}'. {note}"
        if headings := [line[:120] for line in _headings("\n\n".join(blocks))][:MAX_HEADINGS]:
            result["headings"] = headings
    if note:
        result["note"] = note
    result["text"] = text
    return result


class WebToolProvider:
    """Provides the tool that reads public web pages."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="read_page",
                description=(
                    "Read the text of a public web page or online PDF, to answer from it or "
                    "summarize it. Nothing is shown on screen."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "Address starting with http:// or https://.",
                        },
                        "find": {
                            "type": "string",
                            "description": (
                                "Words to look for. In a long document, returns the parts about "
                                "them instead of the beginning."
                            ),
                        },
                    },
                    "required": ["url"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._read_page,
                data_labels=frozenset({UNTRUSTED}),
                sources=lambda page: [{"title": str(page["title"]), "url": str(page["url"])}],
                sends_out=lambda args, text: not typed_by_user(str(args.get("url", "")), text),
                summary_builder=lambda args: f"Read web page {args.get('url', '')}",
            ),
        ]

    async def _read_page(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await read_page(
                args["url"],
                str(args.get("find") or ""),
                run_scripts=self.settings.search.page_scripts == "webkit",
            )
        except PageError as exc:
            return {"error": str(exc), "status": exc.status}
