"""Reading pages that need JavaScript, with macOS's WebKit in a separate process."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

PAGE_SECONDS = 20.0
MAX_PAGE_BYTES = 1_500_000_000
_START_SECONDS = 10.0
_CONNECT_SECONDS = 5.0
_READER = Path(__file__).with_name("webkit_reader.py")
# Pages can use a lot of memory, so only one is loaded at a time.
_one_at_a_time = asyncio.Semaphore(1)

# Returns the addresses of a public site, or raises if it isn't one.
Resolve = Callable[[str, int], Awaitable[list[str]]]


class BrowserError(Exception):
    """The page could not be loaded."""


@dataclass(frozen=True)
class RenderedPage:
    """What a page showed once its scripts had run."""

    url: str
    title: str
    text: str


class CheckingProxy:
    """Connects WebKit to public sites only, at the exact address that was checked.

    It passes on encrypted traffic without reading it.
    """

    def __init__(self, resolve: Resolve) -> None:
        self._resolve = resolve
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> int:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def __aexit__(self, *_error: object) -> None:
        assert self._server is not None
        self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(_CONNECT_SECONDS):
            request = await reader.readuntil(b"\r\n\r\n")
        method, target, _ = request.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        host, _, port = target.rpartition(":")
        upstream = await self._connect(host.strip("[]"), int(port)) if method == "CONNECT" else None
        if upstream is None:
            writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await writer.drain()
            return
        site_reader, site_writer = upstream
        try:
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await asyncio.gather(_copy(reader, site_writer), _copy(site_reader, writer))
        finally:
            site_writer.close()

    async def _connect(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        try:
            addresses = await self._resolve(host, port)
        except Exception:  # Refused or not found. The page only learns that it failed.
            return None
        for address in addresses:
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(_CONNECT_SECONDS):
                    return await asyncio.open_connection(address, port)
        return None


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with suppress(OSError):
        while data := await reader.read(65_536):
            writer.write(data)
            await writer.drain()
    writer.close()


async def render(url: str, resolve: Resolve) -> RenderedPage:
    """Load a page with its scripts, and return the text it shows."""
    async with _one_at_a_time, CheckingProxy(resolve) as port:
        with tempfile.TemporaryDirectory(prefix="alfred-page-") as folder:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(_READER),
                url, str(port), str(PAGE_SECONDS), str(MAX_PAGE_BYTES), folder,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={},
            )
            try:
                async with asyncio.timeout(PAGE_SECONDS + _START_SECONDS):
                    output, _ = await process.communicate()
            except TimeoutError as exc:
                raise BrowserError("time") from exc
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    try:
        result = json.loads(output)
    except ValueError as exc:
        raise BrowserError("failed") from exc
    if problem := result.get("error"):
        raise BrowserError(problem)
    return RenderedPage(result["url"], result["title"], result["text"].strip())
