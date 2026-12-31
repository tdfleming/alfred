"""Tests for Eyes: multi-monitor capture, Retina mapping, visibility hook, and visual_click."""

from __future__ import annotations

import base64
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from alfred.config import Settings, load_settings
from alfred.brain.memory import MemoryStore
from alfred.tools import AuditLogger, ConfirmRequest, ConfirmationManager, SafetyGuard, ToolRegistry
from alfred.tools.eyes import (
    DisplayGeometry,
    EyesToolProvider,
    WindowVisibilityHook,
    _encode_resized_jpeg,
    map_normalized_point,
    select_active_display,
)


def _make_jpeg_bytes(width: int = 32, height: int = 32) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(20, 120, 200)).save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _make_harness(
    tmp_path: Path,
    *,
    auto_approve: bool = True,
    confirm_timeout: float = 0.2,
) -> tuple[Settings, SafetyGuard, ConfirmationManager, list[ConfirmRequest], ToolRegistry]:
    cfg = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
    settings = load_settings(cfg)
    settings.data_dir = str(tmp_path / "alfred_data")
    memory = MemoryStore(settings.db_path)
    guard = SafetyGuard(settings)
    audit = AuditLogger(settings.actions_log_path, memory, guard)
    seen: list[ConfirmRequest] = []
    mgr_ref: dict[str, ConfirmationManager] = {}

    async def _on_request(req: ConfirmRequest) -> None:
        seen.append(req)
        if auto_approve:
            mgr_ref["mgr"].resolve(req.request_id, True, "test")

    confirm_mgr = ConfirmationManager(timeout_seconds=confirm_timeout, on_request=_on_request)
    mgr_ref["mgr"] = confirm_mgr
    registry = ToolRegistry(guard, confirm_mgr, audit)
    return settings, guard, confirm_mgr, seen, registry


class _FakeVisionClient:
    """Fake SplashClient recording complete_vision calls and returning queued replies."""

    def __init__(self, replies: list[str], *, repeat_last: bool = False) -> None:
        self._replies = list(replies)
        self._repeat_last = repeat_last
        self.calls: list[dict[str, Any]] = []

    async def complete_vision(
        self,
        prompt: str,
        images_jpeg: list[bytes],
        *,
        system_prompt: str | None = None,
        effort: str = "low",
        max_tokens: int | None = None,
    ) -> str:
        idx = len(self.calls)
        self.calls.append(
            {
                "prompt": prompt,
                "images_jpeg": images_jpeg,
                "system_prompt": system_prompt,
                "effort": effort,
                "max_tokens": max_tokens,
            }
        )
        if idx < len(self._replies):
            return self._replies[idx]
        if self._repeat_last and self._replies:
            return self._replies[-1]
        return '{"action": "done", "reason": "No more actions"}'


def test_map_normalized_point_handles_negative_origin_and_retina() -> None:
    """Normalized [0, 1000] coordinates map cleanly onto negative-origin and 2x Retina displays."""
    left_monitor = DisplayGeometry(
        display_id=2,
        origin_x=-1920.0,
        origin_y=0.0,
        width=1920.0,
        height=1080.0,
        scale=1.0,
    )
    assert map_normalized_point(500, 250, left_monitor) == (-960.0, 270.0)

    retina_main = DisplayGeometry(
        display_id=1,
        origin_x=0.0,
        origin_y=0.0,
        width=1728.0,
        height=1117.0,
        scale=2.0,
    )
    assert map_normalized_point(1000, 500, retina_main) == (1728.0, 558.5)


@pytest.mark.asyncio
async def test_eyes_always_restores_window_even_when_capture_fails(tmp_path: Path) -> None:
    """WindowVisibilityHook always executes hide then restore via try/finally on capture error."""
    _settings, guard, confirm_mgr, _seen, _registry = _make_harness(tmp_path)
    events: list[str] = []

    class _SpyHook:
        async def hide_for_capture(self) -> None:
            events.append("hide")

        async def restore_after_capture(self) -> None:
            events.append("restore")

    assert isinstance(_SpyHook(), WindowVisibilityHook)

    def _failing_capture() -> tuple[str, DisplayGeometry]:
        raise RuntimeError("screencapture failed")

    provider = EyesToolProvider(
        client=_FakeVisionClient([]),
        confirm_mgr=confirm_mgr,
        safety_guard=guard,
        visibility_hook=_SpyHook(),
        capture_fn=_failing_capture,
        hide_delay_seconds=0.0,
    )

    with pytest.raises(RuntimeError, match="screencapture failed"):
        await provider.capture_active_display()

    assert events == ["hide", "restore"]


@pytest.mark.asyncio
async def test_visual_click_loop_confirms_clicks_and_caps_at_5_steps(tmp_path: Path) -> None:
    """Fake Splash always returning a click executes 5 confirmed clicks and stops at step cap."""
    _settings, guard, confirm_mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    geom = DisplayGeometry(
        display_id=2,
        origin_x=-1920.0,
        origin_y=0.0,
        width=1920.0,
        height=1080.0,
        scale=1.0,
    )
    sample_b64 = base64.b64encode(_make_jpeg_bytes()).decode("ascii")
    captures: list[int] = []
    clicks: list[tuple[float, float, str]] = []

    def _fake_capture() -> tuple[str, DisplayGeometry]:
        captures.append(len(captures) + 1)
        return sample_b64, geom

    def _fake_click(x: float, y: float, action: str) -> dict[str, Any]:
        clicks.append((x, y, action))
        return {"ok": True}

    fake_client = _FakeVisionClient(
        ['{"action": "click", "x": 500, "y": 250, "label": "Continue button"}'],
        repeat_last=True,
    )
    provider = EyesToolProvider(
        client=fake_client,
        confirm_mgr=confirm_mgr,
        safety_guard=guard,
        capture_fn=_fake_capture,
        click_fn=_fake_click,
        max_steps=5,
        hide_delay_seconds=0.0,
        settle_delay_seconds=0.0,
    )
    registry.register_provider(provider)

    out = json.loads(await registry.execute("visual_click", {"goal": "Click Continue"}))

    assert out["ok"] is False
    assert out["status"] == "max_steps_reached"
    assert "5" in out["message"]
    assert len(seen) == 5
    assert all(req.tool_name == "visual_click" for req in seen)
    assert len(clicks) == 5
    assert all(c == (-960.0, 270.0, "click") for c in clicks)
    assert len(captures) == 5
    assert len(fake_client.calls) == 5


@pytest.mark.asyncio
async def test_visual_click_supports_variants_done_denial_and_rejects_non_click(
    tmp_path: Path,
) -> None:
    """visual_click handles double/right click, stops on done, stops on denial, and blocks non-click."""
    _settings, guard, confirm_mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    geom = DisplayGeometry(display_id=1, origin_x=0.0, origin_y=0.0, width=1000.0, height=500.0, scale=2.0)
    sample_b64 = base64.b64encode(_make_jpeg_bytes()).decode("ascii")
    clicks: list[tuple[float, float, str]] = []

    client = _FakeVisionClient(
        [
            '```json\n{"action": "double_click", "x": 250, "y": 500, "label": "Folder"}\n```',
            '{"action": "done", "reason": "Folder opened"}',
        ]
    )
    provider = EyesToolProvider(
        client=client,
        confirm_mgr=confirm_mgr,
        safety_guard=guard,
        capture_fn=lambda: (sample_b64, geom),
        click_fn=lambda x, y, action: clicks.append((x, y, action)) or {"ok": True},
        hide_delay_seconds=0.0,
        settle_delay_seconds=0.0,
    )
    registry.register_provider(provider)

    done_out = json.loads(await registry.execute("visual_click", {"goal": "Open folder"}))
    assert done_out["ok"] is True
    assert done_out["status"] == "done"
    assert clicks == [(250.0, 250.0, "double_click")]
    assert len(seen) == 1

    # Reject non-click VLM actions without requesting confirmation or clicking
    seen.clear()
    clicks.clear()
    client_bad = _FakeVisionClient(['{"action": "type", "text": "secret"}'])
    provider.client = client_bad
    bad_out = json.loads(await registry.execute("visual_click", {"goal": "Do something"}))
    assert bad_out["ok"] is False
    assert clicks == []
    assert seen == []

    # Respect user denial at confirmation step
    _s2, guard2, deny_mgr, deny_seen, deny_reg = _make_harness(tmp_path, auto_approve=False)

    async def _deny_req(req: ConfirmRequest) -> None:
        deny_seen.append(req)
        deny_mgr.resolve(req.request_id, False, "test_deny")

    deny_mgr.on_request = _deny_req
    deny_provider = EyesToolProvider(
        client=_FakeVisionClient(['{"action": "right_click", "x": 100, "y": 100, "label": "Item"}']),
        confirm_mgr=deny_mgr,
        safety_guard=guard2,
        capture_fn=lambda: (sample_b64, geom),
        click_fn=lambda x, y, action: clicks.append((x, y, action)) or {"ok": True},
        hide_delay_seconds=0.0,
        settle_delay_seconds=0.0,
    )
    deny_reg.register_provider(deny_provider)
    denied_out = json.loads(await deny_reg.execute("visual_click", {"goal": "Right click item"}))
    assert denied_out["ok"] is False
    assert denied_out["status"] == "denied"
    assert clicks == []


@pytest.mark.asyncio
async def test_take_screenshot_resizes_image_and_describes_display(tmp_path: Path) -> None:
    """_encode_resized_jpeg scales oversized images to <=1536px and take_screenshot calls vision."""
    big_png_buf = io.BytesIO()
    Image.new("RGBA", (3456, 2234), color=(10, 20, 30, 255)).save(big_png_buf, format="PNG")
    resized_jpeg = _encode_resized_jpeg(big_png_buf.getvalue(), max_edge=1536, quality=82)
    with Image.open(io.BytesIO(resized_jpeg)) as img:
        assert img.format == "JPEG"
        assert max(img.size) == 1536
        assert img.size[0] > img.size[1]

    _settings, guard, confirm_mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    geom = DisplayGeometry(display_id=1, origin_x=0.0, origin_y=0.0, width=1728.0, height=1117.0, scale=2.0)
    fake_client = _FakeVisionClient(["Terminal window with pytest output."])
    provider = EyesToolProvider(
        client=fake_client,
        confirm_mgr=confirm_mgr,
        safety_guard=guard,
        capture_fn=lambda: (base64.b64encode(resized_jpeg).decode("ascii"), geom),
        hide_delay_seconds=0.0,
    )
    registry.register_provider(provider)

    out = json.loads(await registry.execute("take_screenshot", {"question": "What is on screen?"}))
    assert out["ok"] is True
    assert out["description"] == "Terminal window with pytest output."
    assert out["display"]["display_id"] == 1
    assert out["display"]["scale"] == 2.0
    assert seen == []  # take_screenshot is SAFE tier
    assert fake_client.calls[0]["images_jpeg"] == [resized_jpeg]


def test_active_display_selection_fallback_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Display selection prefers focused window display, then cursor display, then main display."""
    bounds_map = {
        1: ((0.0, 0.0), (1512.0, 982.0), (3024, 1512)),
        2: ((-1920.0, 0.0), (1920.0, 1080.0), (1920, 1920)),
    }
    state: dict[str, Any] = {
        "windows": [
            {
                "kCGWindowLayer": 0,
                "kCGWindowOwnerName": "Safari",
                "kCGWindowOwnerPID": 4242,
                "kCGWindowBounds": {"X": -1500, "Y": 100, "Width": 1000, "Height": 700},
            }
        ],
        "cursor": (-1000.0, 300.0),
    }

    class _Pt:
        def __init__(self, x: float, y: float) -> None:
            self.x = x
            self.y = y

    class _Sz:
        def __init__(self, width: float, height: float) -> None:
            self.width = width
            self.height = height

    class _Rect:
        def __init__(self, x: float, y: float, w: float, h: float) -> None:
            self.origin = _Pt(x, y)
            self.size = _Sz(w, h)

    fake_quartz = types.SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
        CGMainDisplayID=lambda: 1,
        CGGetActiveDisplayList=lambda _max, _d, _c: (0, (1, 2), 2),
        CGDisplayBounds=lambda did: _Rect(*bounds_map[did][0], *bounds_map[did][1]),
        CGDisplayCopyDisplayMode=lambda did: did,
        CGDisplayModeGetPixelWidth=lambda did: bounds_map[did][2][0],
        CGDisplayModeGetWidth=lambda did: bounds_map[did][2][1],
        CGWindowListCopyWindowInfo=lambda _opt, _wid: state["windows"],
        CGRectMake=lambda x, y, w, h: _Rect(x, y, w, h),
        CGGetDisplaysWithRect=lambda rect, _m, _d, _c: (
            (0, (2,), 1) if rect.origin.x < 0 else (0, (1,), 1)
        ),
        CGEventCreate=lambda _src: object(),
        CGEventGetLocation=lambda _ev: _Pt(*state["cursor"]),
        CGGetDisplaysWithPoint=lambda pt, _m, _d, _c: (
            (0, (2,), 1) if pt.x < 0 else (0, (1,), 1)
        ),
    )
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)

    # 1. Active window on display 2
    geom_win = select_active_display()
    assert geom_win.display_id == 2
    assert geom_win.origin_x == -1920.0

    # 2. No active window -> cursor on display 2
    state["windows"] = []
    geom_cursor = select_active_display()
    assert geom_cursor.display_id == 2

    # 3. Cursor fails -> fallback to main display (1) with 2x Retina scale
    fake_quartz.CGEventGetLocation = lambda _ev: (_ for _ in ()).throw(RuntimeError("no cursor"))
    geom_main = select_active_display()
    assert geom_main.display_id == 1
    assert geom_main.scale == 2.0


@pytest.mark.asyncio
async def test_screen_recording_permission_denied_surfaces_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Denied Screen Recording TCC permission returns System Settings guidance and restores hook."""
    _settings, guard, confirm_mgr, _seen, registry = _make_harness(tmp_path)
    events: list[str] = []

    class _Hook:
        async def hide_for_capture(self) -> None:
            events.append("hide")

        async def restore_after_capture(self) -> None:
            events.append("restore")

    fake_quartz = types.SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: False)
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)

    provider = EyesToolProvider(
        client=_FakeVisionClient([]),
        confirm_mgr=confirm_mgr,
        safety_guard=guard,
        visibility_hook=_Hook(),
        hide_delay_seconds=0.0,
    )
    registry.register_provider(provider)

    out = json.loads(await registry.execute("take_screenshot", {}))
    assert "Screen Recording" in out["error"]
    assert "Privacy & Security" in out["error"]
    assert events == ["hide", "restore"]


def test_cli_registers_eyes_tools(tmp_path: Path) -> None:
    """build_tool_registry registers take_screenshot and visual_click."""
    from alfred.cli import build_tool_registry

    cfg = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
    settings = load_settings(cfg)
    settings.data_dir = str(tmp_path / "alfred_data")
    memory = MemoryStore(settings.db_path)

    registry, _mgr = build_tool_registry(settings, memory)
    assert {"take_screenshot", "visual_click"}.issubset(set(registry.tools))
