"""Reading web pages: what may be contacted, and what comes back."""

from __future__ import annotations

import gzip
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from alfred.brain.agent import Agent
from alfred.brain.client import ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.tools import web

ARTICLE = (
    "<html><head><title>Bridge opens</title>"
    '<meta property="article:published_time" content="2026-05-04T10:00:00Z"></head><body>'
    "<nav><a href='/'>Home</a></nav><article><h1>Bridge opens</h1>"
    + "".join(f"<p>The new bridge carries {n} thousand cars across the river daily.</p>" for n in range(9))
    + "</article></body></html>"
)


def _pdf(*pages: str) -> bytes:
    """Build a small PDF with one line of text on each page."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET"
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * index} 0 R >>"
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    return out + (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF".encode()
    )


class Site:
    """A web server that plays a public site called site.test."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                code, headers, body = site.pages.get(self.path, (404, {}, b""))
                self.send_response(code)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass  # The reader stopped early, as it should for a huge download.

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://site.test:{self.port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def add(self, path: str, body: bytes | str, mime: str = "text/html", code: int = 200,
            **headers: str) -> str:
        data = body.encode() if isinstance(body, str) else body
        self.pages[path] = (
            code, {"Content-Type": mime, **{k.replace("_", "-"): v for k, v in headers.items()}}, data
        )
        return self.base + path


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    running = Site()
    real = web._resolve_public

    async def resolve(host: str, port: int) -> list[str]:
        return ["127.0.0.1"] if host == "site.test" else await real(host, port)

    monkeypatch.setattr(web, "_resolve_public", resolve)
    yield running
    running.server.shutdown()
    running.server.server_close()


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "0.0.0.0", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
     "100.64.0.1", "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fe80::1%en0",
     "fd00::1", "fec0::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:192.168.1.1",
     "64:ff9b::7f00:1", "2002:7f00:1::", "nonsense"],
)
def test_private_addresses_are_not_public(address: str) -> None:
    assert not web._is_public(address)


@pytest.mark.parametrize("address", ["1.1.1.1", "2606:4700:4700::1111", "64:ff9b::101:101"])
def test_public_addresses_are_public(address: str) -> None:
    assert web._is_public(address)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8001/", "http://localhost:8001/", "http://2130706433/", "http://0x7f.1/",
     "http://[::1]/", "http://[::ffff:7f00:1]/", "http://192.168.1.1/admin"],
)
async def test_this_mac_and_private_networks_are_refused(url: str) -> None:
    with pytest.raises(web.PageError) as refused:
        await web.read_page(url)
    assert refused.value.status == "blocked"


async def test_a_host_with_any_private_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def lookup(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(0, 0, 0, "", ("1.1.1.1", 80)), (0, 0, 0, "", ("127.0.0.1", 80))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(web.PageError, match="Only public"):
        await web._resolve_public("mixed.test", 80)


async def test_public_address_of_the_home_network_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web, "_is_nearby", lambda _address, _port: True)
    with pytest.raises(web.PageError) as refused:
        await web._resolve_public("1.1.1.1", 80)
    assert refused.value.status == "blocked"


def test_nearby_addresses_are_recognized() -> None:
    assert web._is_nearby("127.0.0.1", 80)


@pytest.mark.parametrize("target", ["http://127.0.0.1:{port}/secret", "file:///etc/passwd"])
async def test_redirects_are_checked(site: Site, target: str) -> None:
    site.add("/secret", "secret", "text/plain")
    url = site.add("/go", "", code=302, Location=target.format(port=site.port))
    with pytest.raises(web.PageError):
        await web.read_page(url)
    assert [path for path, _ in site.requests] == ["/go"]


async def test_redirects_are_followed_without_cookies(site: Site) -> None:
    site.add("/new", ARTICLE)
    url = site.add("/old", "", code=301, Location="/new", Set_Cookie="id=1")
    page = await web.read_page(url)
    assert page["url"] == f"{site.base}/new"
    assert not any("cookie" in headers for _, headers in site.requests)
    assert site.requests[0][1]["host"] == f"site.test:{site.port}"
    assert "Alfred" in site.requests[0][1]["user-agent"]


async def test_endless_redirects_stop(site: Site) -> None:
    url = site.add("/loop", "", code=302, Location="/loop")
    with pytest.raises(web.PageError, match="too many times"):
        await web.read_page(url)
    assert len(site.requests) == web.MAX_REDIRECTS + 1


async def test_article_text_title_and_date(site: Site) -> None:
    page = await web.read_page(site.add("/a", ARTICLE))
    assert (page["title"], page["date"]) == ("Bridge opens", "2026-05-04")
    assert "8 thousand cars" in page["text"]
    assert "note" not in page
    # Later turns only see the start of a result.
    assert list(page)[:2] == ["title", "url"]


async def test_pdf_pages_are_numbered(site: Site) -> None:
    page = await web.read_page(
        site.add("/b.pdf", _pdf("Rent is due monthly", "One cat is allowed"), "application/pdf")
    )
    assert "[Page 2]\nOne cat is allowed" in page["text"]


@pytest.mark.parametrize(
    ("body", "mime", "message"),
    [
        (b"%PDF-1.4 broken", "application/pdf", "damaged"),
        (_pdf(""), "application/pdf", "scan"),
        (b"\x00\x01", "image/png", "can't read"),
        (b"<html><body><script>app()</script></body></html>", "text/html", "needs a browser"),
        (b"<html><body><p>Please enable JavaScript to use this site.</p></body></html>",
         "text/html", "needs a browser"),
        (b"", "text/plain", "No readable text"),
    ],
)
async def test_unreadable_files_are_explained(
    site: Site, body: bytes, mime: str, message: str
) -> None:
    with pytest.raises(web.PageError, match=message):
        await web.read_page(site.add("/x", body, mime))


@pytest.mark.parametrize(("code", "status"), [(403, "refused"), (429, "refused"), (404, "not_found")])
async def test_refusals_are_explained(site: Site, code: int, status: str) -> None:
    with pytest.raises(web.PageError) as failed:
        await web.read_page(site.add("/x", ARTICLE, code=code))
    assert failed.value.status == status


async def test_download_size_is_limited_after_decompression(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web, "MAX_DOWNLOAD_BYTES", 100_000)
    url = site.add("/big", gzip.compress(b"a" * 5_000_000), "text/plain", Content_Encoding="gzip")
    with pytest.raises(web.PageError, match="larger than"):
        await web.read_page(url)


async def test_slow_extraction_is_stopped(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "EXTRACT_SECONDS", 0.001)
    with pytest.raises(web.PageError, match="too complicated"):
        await web.read_page(site.add("/a", ARTICLE))


async def test_pages_with_only_menus_are_flagged(site: Site) -> None:
    menu = "".join(f"<p>{word}</p>" for word in ("Terms", "Privacy", "Creators", "Press")) * 4
    page = "<html><body><script>start()</script><article>{}</article></body></html>"
    scraps = await web.read_page(site.add("/menu", page.format(menu)))
    assert "only scraps" in scraps["note"].lower() and "Creators" in scraps["text"]

    sentence = "<p>The museum is open every day from ten until five, except on Mondays.</p>"
    assert "note" not in await web.read_page(site.add("/short", page.format(menu + sentence)))
    plain = page.replace("<script>start()</script>", "")
    assert "note" not in await web.read_page(site.add("/plain", plain.format(menu)))


async def test_long_documents_can_be_searched(site: Site) -> None:
    parts = [f"Section {n}. " + "Ordinary words fill this space. " * 20 for n in range(100)]
    parts[70] = "Parental leaves last sixteen weeks."
    url = site.add("/long", "\n\n".join(parts), "text/plain")

    start = await web.read_page(url)
    assert len(start["text"]) <= web.MAX_TEXT_CHARS
    assert "only the beginning is shown" in start["note"]

    found = await web.read_page(url, "parental leave")
    assert "sixteen weeks" in found["text"]
    assert len(found["text"]) < 3_000
    assert "Section 69." in found["text"] and "Section 10." not in found["text"]

    assert "Nothing matched 'zebra'" in (await web.read_page(url, "zebra"))["note"]


async def test_read_page_marks_the_chat_and_records_its_source(
    site: Site, tmp_path: Path
) -> None:
    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)
    registry, _ = build_tool_registry(settings, memory)
    session = memory.create_session()
    url = site.add("/a", ARTICLE)

    output = await registry.execute("read_page", {"url": url}, session_id=session, user_text="")
    assert memory.get_data_labels(session) == {"untrusted"}

    agent = Agent(None, memory, settings, registry=registry, session_id=session)  # type: ignore[arg-type]
    call = ToolCallRequest(id="1", name="read_page", arguments_json=json.dumps({"url": url}))
    failed = await registry.execute("read_page", {"url": f"{site.base}/none"}, session_id=session)
    records = [agent._record_tool(call, out) for out in (output, output, failed)]
    memory.append_message(session, "assistant", "It opened.", tool_records=records)

    # Opened twice, listed once. The page that failed is not a source.
    assert memory.get_last_sources(session) == [{"title": "Bridge opens", "url": url}]
    assert "tool_records" not in memory.get_messages(session)[0]
    memory.append_message(session, "user", "Thanks")
    assert memory.get_last_sources(session) == []


async def test_reading_asks_first_when_private_data_could_leak(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    registry, _ = build_tool_registry(settings, MemoryStore(settings.db_path))
    sends_out = registry.tools["read_page"].sends_out
    assert sends_out is not None
    assert sends_out({"url": "https://evil.test/?d=secret"}, "Summarize my email")
    assert not sends_out({"url": "https://example.com/a"}, "Read https://example.com/a please")
