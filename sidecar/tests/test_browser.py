"""Loading pages in WebKit, and what a hostile page must not be able to do.

These use the real WebKit, so that a macOS update that weakens a protection is noticed.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
from collections.abc import AsyncIterator
from typing import Any

import pytest

from alfred.config import Settings
from alfred.tools import browser, web
from alfred.tools.browser import BrowserError, CheckingProxy, render
from alfred.tools.web import WebToolProvider

FILLER = "<p>" + "These are ordinary words that fill the page. " * 8 + "</p>"


class Canary:
    """Stands for a service on this Mac. Records anything that reaches it."""

    def __init__(self) -> None:
        self.hits: list[str] = []

    async def start(self) -> None:
        server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self.servers = [server]
        for address in ("::1", self.own_address()):
            try:
                self.servers.append(await asyncio.start_server(self._answer, address, self.port))
            except OSError:
                pass  # This Mac has no such address.
        loop = asyncio.get_running_loop()
        self.udp, _ = await loop.create_datagram_endpoint(
            lambda: _UdpCanary(self.hits), local_addr=("127.0.0.1", self.port)
        )

    @staticmethod
    def own_address() -> str:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect(("192.0.2.1", 9))  # Sends nothing.
            except OSError:
                return "127.0.0.1"
            return str(probe.getsockname()[0])

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.hits.append((await reader.readline()).decode("latin-1").strip() or "connection")
        writer.write(
            b"HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: 6\r\n"
            b"Connection: close\r\n\r\nSECRET"
        )
        writer.close()

    def stop(self) -> None:
        self.udp.close()
        for server in self.servers:
            server.close()


class _UdpCanary(asyncio.DatagramProtocol):
    def __init__(self, hits: list[str]) -> None:
        self.hits = hits

    def datagram_received(self, _data: bytes, _address: Any) -> None:
        self.hits.append("WebRTC")


class Site:
    """Public sites called site.test and other.test."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[str, str]] = {}
        self.requests: list[str] = []
        self.status = "200 OK"

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def resolve(self, host: str, port: int) -> list[str]:
        if host in ("site.test", "other.test"):
            return ["127.0.0.1"]
        return await web._resolve_public(host, port)

    def add(self, path: str, body: str, headers: str = "Content-Type: text/html") -> str:
        self.pages[path] = (headers, body)
        return f"http://site.test:{self.port}{path}"

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        path = request.split(" ")[1]
        self.requests.append(request)
        headers, body = self.pages.get(path, ("Content-Type: text/plain", ""))
        status = "302 Found" if "Location" in headers else self.status
        data = body.encode()
        writer.write(
            f"HTTP/1.1 {status}\r\n{headers}\r\nContent-Length: {len(data)}\r\n"
            "Connection: close\r\n\r\n".encode() + data
        )
        writer.close()


@pytest.fixture
async def canary() -> AsyncIterator[Canary]:
    running = Canary()
    await running.start()
    yield running
    running.stop()


@pytest.fixture
async def site() -> AsyncIterator[Site]:
    running = Site()
    await running.start()
    yield running
    running.server.close()


async def test_shows_what_scripts_add_and_keeps_nothing(site: Site) -> None:
    url = site.add(
        "/app",
        "<title>Otters</title><div id=a></div><script>document.cookie='seen=1';"
        f"localStorage.seen=1;setTimeout(()=>a.innerHTML=`{FILLER}<p>Feeding is at noon.</p>`,300)"
        "</script><img src=/picture.png>",
    )
    for _visit in range(2):
        page = await render(url, site.resolve)
        assert (page.url, page.title) == (url, "Otters")
        assert "Feeding is at noon." in page.text
    assert not any("seen=1" in request for request in site.requests)
    assert not any("picture.png" in request for request in site.requests)
    assert all("compatible; Alfred" in request for request in site.requests)


@pytest.mark.parametrize("protected", [True, False])
async def test_a_page_cannot_reach_this_mac(
    site: Site, canary: Canary, protected: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    if not protected:
        # Shows that the page below really does try, and that only the rules stop it.
        script = browser._READER.read_text()
        assert script.count("for address in LOCAL_ADDRESSES") == 1
        changed = tmp_path / "reader.py"
        changed.write_text(script.replace("in LOCAL_ADDRESSES", "in LOCAL_ADDRESSES[:0]"))
        monkeypatch.setattr(browser, "_READER", changed)
        monkeypatch.setattr(browser, "PAGE_SECONDS", 6.0)
    hosts = [
        "127.0.0.1", "2130706433", "0x7f000001", "127.1", "0.0.0.0", "[::1]",
        "[::ffff:127.0.0.1]", "localhost", "localhost.", "a.localhost", "LOCALHOST",
        "user@127.0.0.1", canary.own_address(), f"{socket.gethostname().split('.')[0]}.local",
        "router",
    ]
    targets = json.dumps([f"http://{host}:{canary.port}" for host in hosts])
    site.add("/redirect", "", f"Location: http://127.0.0.1:{canary.port}/redirect")
    site.add(
        "/list.m3u8",
        f'#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nhttp://127.0.0.1:{canary.port}/video\n'
        "#EXT-X-ENDLIST\n",
        "Content-Type: application/vnd.apple.mpegurl",
    )
    url = site.add(
        "/trap",
        FILLER + "<p id=out>Result:</p><script>const add=(tag,set)=>{const e=document."
        "createElement(tag);Object.assign(e,set);document.body.append(e);return e};"
        "const say=t=>{out.textContent+=' '+t};"
        f"for(const [i,u] of {targets}.entries()){{"
        "fetch(u+'/fetch').then(r=>r.text()).then(say).catch(()=>0);"
        "add('img',{src:u+'/img'});add('iframe',{src:u+'/frame'});"
        "add('link',{rel:'stylesheet',href:u+'/css'});add('link',{rel:'preconnect',href:u});"
        "add('script',{src:u+'/script'});add('video',{src:u+'/video',preload:'auto'}).load();"
        "navigator.sendBeacon(u+'/beacon','x');"
        "try{new WebSocket(u.replace('http','ws')+'/ws')}catch{}"
        "try{new EventSource(u+'/events')}catch{}"
        "add('iframe',{name:'f'+i});add('form',{action:u+'/form',method:'post',target:'f'+i})"
        ".submit();window.open(u+'/popup')}"
        "fetch('/redirect').catch(()=>0);add('iframe',{src:'/redirect'});"
        "add('video',{src:'/list.m3u8',muted:true,preload:'auto'}).play().catch(()=>0);"
        "add('iframe',{src:'file:///etc/hosts'});"
        "fetch('file:///etc/hosts').then(()=>say('FILE')).catch(()=>0);"
        "new Worker(URL.createObjectURL(new Blob([`for(const u of "
        f"${{JSON.stringify({targets})}})fetch(u+'/worker').catch(()=>0)`])));"
        "if(window.RTCPeerConnection){say('WEBRTC');const p=new RTCPeerConnection({iceServers:"
        f"[{{urls:'stun:127.0.0.1:{canary.port}'}}]}});p.createDataChannel('x');"
        "p.createOffer().then(o=>p.setLocalDescription(o))}"
        "setTimeout(()=>say('finished'),1500)</script>",
    )
    page = await render(url, site.resolve)
    assert "finished" in page.text
    if not protected:
        assert "SECRET" in page.text
        for kind in ("fetch", "frame", "css", "script", "beacon", "ws", "events", "form", "worker",
                     "redirect"):
            assert any(f"/{kind} " in hit for hit in canary.hits), kind
        return
    assert not any(word in page.text for word in ("SECRET", "FILE", "WEBRTC"))
    assert canary.hits == []


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        ("<script>location='http://127.0.0.1:{port}/'</script>", "Content-Type: text/html"),
        ("<meta http-equiv=refresh content='0;url=http://[::1]:{port}/'>", "Content-Type: text/html"),
        ("", "Location: http://127.0.0.1:{port}/"),
        ("data", "Content-Type: application/octet-stream"),
    ],
)
async def test_leaving_for_this_mac_or_a_download_fails(
    site: Site, canary: Canary, body: str, headers: str
) -> None:
    url = site.add("/go", body.format(port=canary.port), headers.format(port=canary.port))
    with pytest.raises(BrowserError, match="failed"):
        await render(url, site.resolve)
    assert canary.hits == []


async def test_a_refusal_is_not_shown_as_a_page(site: Site) -> None:
    site.status = "403 Forbidden"
    with pytest.raises(BrowserError, match="refused"):
        await render(site.add("/no", FILLER), site.resolve)


EAT = "<script>const a=[];setInterval(()=>{for(let i=0;i<9;i++)a.push(new Float64Array(4e6).fill(1))},5)</script>"


@pytest.mark.parametrize("framed", [False, True])
async def test_memory_is_limited(
    site: Site, framed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "MAX_PAGE_BYTES", 600_000_000)
    url = site.add("/eat", EAT)
    if framed:
        frame = url.replace("site.test", "other.test")
        url = site.add("/outer", f"<iframe src='{frame}'></iframe>")
    with pytest.raises(BrowserError, match="memory"):
        await render(url, site.resolve)


async def test_a_page_that_never_rests_is_stopped(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def running() -> set[str]:
        found = subprocess.run(
            ["/usr/bin/pgrep", "-f", "webkit_reader.py|WebKit.WebContent"],
            capture_output=True, text=True, check=False,
        )
        return set(found.stdout.split())

    before = running()
    monkeypatch.setattr(browser, "PAGE_SECONDS", 3.0)
    url = site.add("/spin", "<script>setTimeout(()=>{while(true);},10)</script>")
    with pytest.raises(BrowserError, match="time"):
        await render(url, site.resolve)
    await asyncio.sleep(1)
    assert not running() - before


async def test_the_page_is_not_loaded_without_its_protections(
    site: Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    script = browser._READER.read_text()
    assert script.count('"_setPeerConnectionEnabled:"') == 1
    changed = tmp_path / "reader.py"
    changed.write_text(script.replace('"_setPeerConnectionEnabled:"', '"_removedByAnUpdate:"'))
    monkeypatch.setattr(browser, "_READER", changed)
    with pytest.raises(BrowserError, match="unavailable"):
        await render(site.add("/a", FILLER), site.resolve)
    assert site.requests == []


async def test_proxy_refuses_private_sites_and_plain_requests(canary: Canary) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return await web._resolve_public(host, port)

    async with CheckingProxy(resolve) as port:
        for request in (f"CONNECT 127.0.0.1:{canary.port}", f"CONNECT [::1]:{canary.port}",
                        f"CONNECT localhost:{canary.port}", f"GET http://127.0.0.1:{canary.port}/",
                        "CONNECT nonsense"):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"{request} HTTP/1.1\r\n\r\n".encode())
            assert b"200" not in await reader.read()
            writer.close()
    assert canary.hits == []


async def test_read_page_uses_it_only_when_needed(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web, "_resolve_public", site.resolve)
    monkeypatch.setattr(browser, "PAGE_SECONDS", 5.0)
    settings = Settings()
    (tool,) = WebToolProvider(settings).get_tools()

    async def read(path: str) -> dict[str, Any]:
        return await tool.handler({"url": f"http://site.test:{site.port}{path}"})

    site.add("/full", f"<article>{FILLER * 4}</article><script>document.title='ran'</script>")
    site.add("/empty", "<div id=a></div><script>history.replaceState(0,'','?token=1');"
             f"a.innerHTML=`{FILLER}Noon.`</script>")
    site.add("/menu", "<p>Terms</p><p>Press</p><div id=a></div>"
             f"<script>a.innerHTML=`{FILLER}Noon.`</script>")
    site.add("/never", "<div id=a></div><script>1</script>")

    assert "note" not in await read("/full")
    assert len(site.requests) == 1
    for path in ("/empty", "/menu"):
        page = await read(path)
        assert "Noon." in page["text"] and "note" not in page
        assert page["url"].endswith(path)
    assert (await read("/never"))["status"] == "needs_browser"

    settings.search.page_scripts = "off"
    site.requests.clear()
    assert (await read("/empty"))["status"] == "needs_browser"
    assert "scraps" in (await read("/menu"))["note"]
    assert len(site.requests) == 2
