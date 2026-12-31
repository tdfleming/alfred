"""WebSocket event bus and WindowVisibilityHook synchronization for Alfred."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class EventBus:
    """Broadcasts structured JSON events to WebSocket clients and coordinates capture hiding."""

    def __init__(self, capture_ack_timeout: float = 2.0) -> None:
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._capture_ack_timeout = max(0.0, float(capture_ack_timeout))
        self._capture_ack_event: asyncio.Event | None = None
        self._mode_ack_events: dict[str, asyncio.Event] = {}
        self._capture_lock: asyncio.Lock | None = None
        self._capture_lock_loop: asyncio.AbstractEventLoop | None = None

    @property
    def client_count(self) -> int:
        """Number of currently connected WebSocket clients."""
        return len(self._clients)

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Bind the server event loop used to serialize WebSocket writes."""
        self._loop = loop or asyncio.get_running_loop()

    def _get_capture_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._capture_lock is None or self._capture_lock_loop is not loop:
            self._capture_lock = asyncio.Lock()
            self._capture_lock_loop = loop
        return self._capture_lock

    async def connect(self, ws: WebSocket) -> None:
        """Accept and register a WebSocket client on the current event loop."""
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.get_running_loop()
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        """Unregister a WebSocket client and release any orphaned capture/mode waits."""
        self._clients.discard(ws)
        if not self._clients:
            if self._capture_ack_event is not None:
                self._capture_ack_event.set()
            for ev in list(self._mode_ack_events.values()):
                ev.set()

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        """Send an event envelope to every connected client, marshaling onto the server loop."""
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        target_loop = self._loop
        if (
            target_loop is not None
            and not target_loop.is_closed()
            and running_loop is not target_loop
        ):
            future = asyncio.run_coroutine_threadsafe(
                self._broadcast_on_loop(event_type, payload), target_loop
            )
            await asyncio.wrap_future(future)
            return

        await self._broadcast_on_loop(event_type, payload)

    async def _broadcast_on_loop(self, event_type: str, payload: dict[str, Any]) -> None:
        clients = list(self._clients)
        if not clients:
            return
        message = {"type": event_type, "payload": payload}
        dead: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(message)
            except Exception:
                logger.debug("Removing disconnected WebSocket client during %s", event_type)
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    def ack_capture(self) -> bool:
        """Signal that the UI has hidden Alfred's windows for screen capture."""
        event = self._capture_ack_event
        if event is None or event.is_set():
            return False
        loop = self._loop
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop is not None and not loop.is_closed() and running_loop is not loop:
            loop.call_soon_threadsafe(event.set)
        else:
            event.set()
        return True

    async def hide_for_capture(self) -> None:
        """Broadcast hide_for_capture and wait for ack (or timeout) if any client is connected."""
        async with self._get_capture_lock():
            if not self._clients:
                return
            event = asyncio.Event()
            self._capture_ack_event = event
            try:
                await self.broadcast("hide_for_capture", {})
                if not self._clients or event.is_set():
                    return
                try:
                    await asyncio.wait_for(event.wait(), timeout=self._capture_ack_timeout)
                except asyncio.TimeoutError:
                    logger.warning(
                        "Timed out after %.2fs waiting for hide_for_capture acknowledgement",
                        self._capture_ack_timeout,
                    )
            finally:
                if self._capture_ack_event is event:
                    self._capture_ack_event = None

    async def restore_after_capture(self) -> None:
        """Broadcast restore_after_capture to connected UI clients."""
        await self.broadcast("restore_after_capture", {})

    def ack_window_mode(self, request_id: str) -> bool:
        """Signal that the UI executed a set_window_mode command."""
        event = self._mode_ack_events.get(request_id)
        if event is None or event.is_set():
            return False
        loop = self._loop
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop is not None and not loop.is_closed() and running_loop is not loop:
            loop.call_soon_threadsafe(event.set)
        else:
            event.set()
        return True

    async def set_window_mode(self, mode: str, *, timeout: float | None = None) -> bool:
        """Broadcast set_window_mode with a request_id and wait for UI acknowledgement."""
        if not self._clients:
            return False
        request_id = uuid.uuid4().hex
        event = asyncio.Event()
        self._mode_ack_events[request_id] = event
        wait_timeout = self._capture_ack_timeout if timeout is None else max(0.0, float(timeout))
        try:
            await self.broadcast(
                "set_window_mode", {"mode": mode, "request_id": request_id}
            )
            if not self._clients:
                return False
            if event.is_set():
                return True
            try:
                await asyncio.wait_for(event.wait(), timeout=wait_timeout)
                return True
            except asyncio.TimeoutError:
                logger.warning(
                    "Timed out after %.2fs waiting for set_window_mode('%s') acknowledgement",
                    wait_timeout,
                    mode,
                )
                return False
        finally:
            self._mode_ack_events.pop(request_id, None)
