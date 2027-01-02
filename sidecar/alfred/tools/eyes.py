"""Multi-monitor Retina screen capture and 5-step confirmation-gated visual click tools."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import io
import json
import math
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from PIL import Image

from alfred.tools.accessibility import Apps
from alfred.tools.input import (
    ACCESSIBILITY_ERROR,
    InputToolProvider,
    click_target,
    is_accessibility_trusted,
)
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED
from alfred.tools.registry import Tool
from alfred.tools.safety import ConfirmationManager, SafetyGuard, SafetyTier

SCREEN_RECORDING_ERROR = (
    "Screen Recording permission is not granted. "
    "Enable Alfred in System Settings → Privacy & Security → Screen Recording and try again."
)

_MAX_IMAGE_EDGE = 1536
_JPEG_QUALITY = 82
_HIDE_DELAY_SECONDS = 0.1
_SETTLE_DELAY_SECONDS = 0.4
_DEFAULT_MAX_STEPS = 5
_CAPTURE_TIMEOUT_SECONDS = 10.0

_ALLOWED_CLICK_ACTIONS = frozenset({"click", "double_click", "right_click"})
_SYSTEM_WINDOW_OWNERS = frozenset({"WindowManager", "Dock", "Window Server"})

_VISUAL_SYSTEM_PROMPT = (
    "You are a macOS GUI grounding assistant. Inspect the screenshot and return ONLY a single "
    "JSON object with no surrounding prose. Coordinates x and y must use normalized 0..1000 "
    "range where (0, 0) is top-left and (1000, 1000) is bottom-right of the image. "
    "Allowed actions: 'click', 'double_click', 'right_click', 'done', 'abort'."
)


@dataclass(frozen=True)
class DisplayGeometry:
    """Logical screen bounds and Retina pixel scale for a single macOS display."""

    display_id: int
    origin_x: float
    origin_y: float
    width: float
    height: float
    scale: float = 1.0


@runtime_checkable
class WindowVisibilityHook(Protocol):
    """Hook used to hide Alfred's own windows during screen capture and always restore them."""

    async def hide_for_capture(self) -> None:
        """Hide Alfred overlay/panel windows prior to capture."""
        ...

    async def restore_after_capture(self) -> None:
        """Restore Alfred overlay/panel windows after capture."""
        ...


def map_normalized_point(
    x_norm: float, y_norm: float, geom: DisplayGeometry
) -> tuple[float, float]:
    """Map normalized [0, 1000] image coordinates into global macOS logical screen points."""
    return (
        geom.origin_x + (float(x_norm) / 1000.0) * geom.width,
        geom.origin_y + (float(y_norm) / 1000.0) * geom.height,
    )


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _load_quartz() -> Any:
    import Quartz

    return Quartz


def _frontmost_app_pid() -> int | None:
    try:
        import AppKit

        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is not None:
            return int(app.processIdentifier())
    except Exception:
        return None
    return None


def get_display_geometry(display_id: int, quartz: Any | None = None) -> DisplayGeometry:
    """Read logical bounds and pixel scale factor for a Quartz display ID."""
    q = quartz or _load_quartz()
    bounds = q.CGDisplayBounds(display_id)
    scale = 1.0
    try:
        mode = q.CGDisplayCopyDisplayMode(display_id)
        if mode is not None:
            logical_w = float(q.CGDisplayModeGetWidth(mode))
            pixel_w = float(q.CGDisplayModeGetPixelWidth(mode))
            if logical_w > 0.0 and pixel_w > 0.0:
                scale = pixel_w / logical_w
    except Exception:
        scale = 1.0

    return DisplayGeometry(
        display_id=int(display_id),
        origin_x=float(bounds.origin.x),
        origin_y=float(bounds.origin.y),
        width=float(bounds.size.width),
        height=float(bounds.size.height),
        scale=scale,
    )


def _find_active_window_bounds(quartz: Any) -> tuple[float, float, float, float] | None:
    try:
        opts = quartz.kCGWindowListOptionOnScreenOnly | quartz.kCGWindowListExcludeDesktopElements
        windows = quartz.CGWindowListCopyWindowInfo(opts, quartz.kCGNullWindowID)
    except Exception:
        return None

    if not windows:
        return None

    front_pid = _frontmost_app_pid()
    own_pid = os.getpid()
    candidates: list[tuple[int | None, tuple[float, float, float, float]]] = []

    for win in windows:
        if not isinstance(win, dict):
            continue
        if int(win.get("kCGWindowLayer", -1)) != 0:
            continue
        owner = str(win.get("kCGWindowOwnerName") or "")
        if owner in _SYSTEM_WINDOW_OWNERS:
            continue
        pid_raw = win.get("kCGWindowOwnerPID")
        pid = int(pid_raw) if isinstance(pid_raw, (int, float)) else None
        if pid == own_pid:
            continue
        bounds = win.get("kCGWindowBounds")
        if not isinstance(bounds, dict):
            continue
        w = float(bounds.get("Width", 0.0))
        h = float(bounds.get("Height", 0.0))
        if w <= 50.0 or h <= 50.0:
            continue
        rect = (
            float(bounds.get("X", 0.0)),
            float(bounds.get("Y", 0.0)),
            w,
            h,
        )
        candidates.append((pid, rect))

    if not candidates:
        return None

    if front_pid is not None and front_pid != own_pid:
        for pid, rect in candidates:
            if pid == front_pid:
                return rect
    return candidates[0][1]


def select_active_display(quartz: Any | None = None) -> DisplayGeometry:
    """Select the display containing the focused window, falling back to cursor then main."""
    q = quartz or _load_quartz()

    win_bounds = _find_active_window_bounds(q)
    if win_bounds is not None:
        try:
            rect = q.CGRectMake(*win_bounds)
            err, ids, _count = q.CGGetDisplaysWithRect(rect, 4, None, None)
            if err == 0 and ids:
                return get_display_geometry(int(ids[0]), q)
        except Exception:
            pass

    try:
        ev = q.CGEventCreate(None)
        pt = q.CGEventGetLocation(ev)
        err, ids, _count = q.CGGetDisplaysWithPoint(pt, 4, None, None)
        if err == 0 and ids:
            return get_display_geometry(int(ids[0]), q)
    except Exception:
        pass

    return get_display_geometry(int(q.CGMainDisplayID()), q)


def _display_index_for_screencapture(display_id: int, quartz: Any) -> int:
    main_id = int(quartz.CGMainDisplayID())
    if display_id == main_id:
        return 1
    try:
        err, ids, _count = quartz.CGGetActiveDisplayList(16, None, None)
        if err == 0 and ids:
            ordered = [main_id] + [int(d) for d in ids if int(d) != main_id]
            if display_id in ordered:
                return ordered.index(display_id) + 1
    except Exception:
        pass
    return 1


def _encode_resized_jpeg(
    raw_image: bytes,
    *,
    max_edge: int = _MAX_IMAGE_EDGE,
    quality: int = _JPEG_QUALITY,
) -> bytes:
    """Decode raw PNG/image bytes, downscale longest edge to <= max_edge, and JPEG-encode."""
    with Image.open(io.BytesIO(raw_image)) as img:
        rgb = img.convert("RGB") if img.mode != "RGB" else img.copy()
        if max(rgb.size) > max_edge:
            rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


async def _capture_display_with_macos() -> tuple[str, DisplayGeometry]:
    """Capture the active macOS display via screencapture and return (jpeg_b64, DisplayGeometry)."""
    quartz = _load_quartz()
    if not bool(quartz.CGPreflightScreenCaptureAccess()):
        raise PermissionError(SCREEN_RECORDING_ERROR)

    geom = select_active_display(quartz)
    display_index = _display_index_for_screencapture(geom.display_id, quartz)

    with tempfile.TemporaryDirectory(prefix="alfred_eye_") as tmp_dir:
        tmp_png = Path(tmp_dir) / "capture.png"
        proc = await asyncio.create_subprocess_exec(
            "screencapture",
            "-x",
            "-t",
            "png",
            "-D",
            str(display_index),
            str(tmp_png),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=_CAPTURE_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise RuntimeError("screencapture timed out.")
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise

        if proc.returncode != 0 or not tmp_png.exists():
            stderr = stderr_b.decode("utf-8", errors="replace").strip()
            raise RuntimeError(stderr or f"screencapture exited with code {proc.returncode}.")

        raw_png = tmp_png.read_bytes()

    jpeg_bytes = await asyncio.to_thread(
        _encode_resized_jpeg,
        raw_png,
        max_edge=_MAX_IMAGE_EDGE,
        quality=_JPEG_QUALITY,
    )
    return base64.b64encode(jpeg_bytes).decode("ascii"), geom


def _parse_visual_action(raw_text: str) -> dict[str, Any]:
    """Extract and validate a JSON visual action payload from VLM output."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Vision model returned an empty response.")

    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        obj_match = re.search(r"\{.*\}", text, re.DOTALL)
        if not obj_match:
            raise ValueError(f"Vision model did not return valid JSON: {raw_text!r}")
        parsed = json.loads(obj_match.group(0))

    if not isinstance(parsed, dict):
        raise ValueError("Vision model JSON response must be an object.")
    return parsed


def _default_quartz_click(x: float, y: float, action: str) -> dict[str, Any]:
    if action == "click":
        return InputToolProvider._mouse_click({"x": x, "y": y, "button": "left", "clicks": 1})
    if action == "double_click":
        return InputToolProvider._mouse_click({"x": x, "y": y, "button": "left", "clicks": 2})
    if action == "right_click":
        return InputToolProvider._mouse_click({"x": x, "y": y, "button": "right", "clicks": 1})
    return {"error": f"Unsupported click action: {action}"}


class EyesToolProvider:
    """Provides multi-monitor screen inspection and confirmation-gated visual clicking."""

    def __init__(
        self,
        client: Any,
        confirm_mgr: ConfirmationManager | None = None,
        *,
        safety_guard: SafetyGuard | None = None,
        visibility_hook: WindowVisibilityHook | None = None,
        capture_fn: Callable[[], Any] | None = None,
        click_fn: Callable[[float, float, str], Any] | None = None,
        max_steps: int = _DEFAULT_MAX_STEPS,
        hide_delay_seconds: float = _HIDE_DELAY_SECONDS,
        settle_delay_seconds: float = _SETTLE_DELAY_SECONDS,
        apps: Apps | None = None,
    ) -> None:
        self.apps = apps or Apps()
        self.client = client
        self.confirm_mgr = confirm_mgr
        self.safety_guard = safety_guard
        self.visibility_hook = visibility_hook
        self._capture_fn = capture_fn
        self._click_fn = click_fn
        self.max_steps = max(1, int(max_steps))
        self.hide_delay_seconds = max(0.0, float(hide_delay_seconds))
        self.settle_delay_seconds = max(0.0, float(settle_delay_seconds))

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="take_screenshot",
                description=(
                    "Capture the active display (hiding Alfred's UI) and describe what is on screen."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "Optional question or focus area for screen inspection.",
                        }
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._take_screenshot,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda _args: "Take screenshot of active display",
            ),
            Tool(
                name="visual_click",
                description=(
                    "Visually locate and click a UI target on the active display "
                    "(click, double_click, or right_click only; confirms every click; max 5 steps)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "goal": {
                            "type": "string",
                            "description": "Description of the UI element or goal to click.",
                        }
                    },
                    "required": ["goal"],
                },
                # Confirmation is requested per step with exact mapped (x, y) target details
                # to avoid an uninformative pre-step confirmation prompt before step 1.
                safety_tier=SafetyTier.SAFE,
                handler=self._visual_click,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda args: f"Visual click: {args.get('goal', '')}",
            ),
        ]

    async def capture_active_display(self) -> tuple[str, DisplayGeometry]:
        """Hide Alfred windows, wait briefly, capture active display, and always restore via finally."""
        if self.visibility_hook is not None:
            await _maybe_await(self.visibility_hook.hide_for_capture())
        try:
            if self.visibility_hook is not None and self.hide_delay_seconds > 0:
                await asyncio.sleep(self.hide_delay_seconds)
            if self._capture_fn is not None:
                raw_img, geom = await _maybe_await(self._capture_fn())
            else:
                raw_img, geom = await _capture_display_with_macos()
        finally:
            if self.visibility_hook is not None:
                await _maybe_await(self.visibility_hook.restore_after_capture())

        if isinstance(raw_img, (bytes, bytearray)):
            jpeg_b64 = base64.b64encode(bytes(raw_img)).decode("ascii")
        else:
            jpeg_b64 = str(raw_img)
        return jpeg_b64, geom

    async def _take_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_question = args.get("question")
        question = (
            str(raw_question).strip()
            if isinstance(raw_question, str) and raw_question.strip()
            else "Describe what is currently visible on the active display."
        )

        try:
            jpeg_b64, geom = await self.capture_active_display()
        except PermissionError as exc:
            return {"error": str(exc), "status": "permission_denied"}

        jpeg_bytes = base64.b64decode(jpeg_b64)
        if self.client is None:
            return {
                "ok": True,
                "display": asdict(geom),
                "image_bytes": len(jpeg_bytes),
            }

        description = await self.client.complete_vision(
            question,
            [jpeg_bytes],
            effort="low",
        )
        return {
            "ok": True,
            "display": asdict(geom),
            "description": description,
        }

    async def _visual_click(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_goal = args.get("goal") or args.get("target")
        if not isinstance(raw_goal, str) or not raw_goal.strip():
            return {"ok": False, "status": "error", "error": "goal must be a non-empty string."}
        goal = raw_goal.strip()

        if self.client is None:
            return {"ok": False, "status": "error", "error": "Vision client is not configured."}
        if self.confirm_mgr is None:
            return {
                "ok": False,
                "status": "error",
                "error": "ConfirmationManager is required for visual_click.",
            }
        if self._click_fn is None and not is_accessibility_trusted():
            return {"ok": False, "status": "permission_denied", "error": ACCESSIBILITY_ERROR}

        executed_steps: list[dict[str, Any]] = []

        for step in range(1, self.max_steps + 1):
            try:
                jpeg_b64, geom = await self.capture_active_display()
            except PermissionError as exc:
                return {
                    "ok": False,
                    "status": "permission_denied",
                    "error": str(exc),
                    "steps": executed_steps,
                }

            jpeg_bytes = base64.b64decode(jpeg_b64)
            prompt = self._build_step_prompt(goal, step, executed_steps)
            raw_reply = await self.client.complete_vision(
                prompt,
                [jpeg_bytes],
                system_prompt=_VISUAL_SYSTEM_PROMPT,
                effort="low",
            )

            try:
                payload = _parse_visual_action(raw_reply)
            except ValueError as exc:
                return {
                    "ok": False,
                    "status": "aborted",
                    "error": str(exc),
                    "steps": executed_steps,
                }

            action = str(payload.get("action") or "").strip().lower()
            if action == "done":
                return {
                    "ok": True,
                    "status": "done",
                    "reason": str(payload.get("reason") or "Goal completed."),
                    "steps": executed_steps,
                }
            if action == "abort":
                return {
                    "ok": False,
                    "status": "aborted",
                    "error": str(payload.get("reason") or "Target could not be located."),
                    "steps": executed_steps,
                }
            if action not in _ALLOWED_CLICK_ACTIONS:
                return {
                    "ok": False,
                    "status": "invalid_action",
                    "error": (
                        f"Unsupported visual_click action {action!r}; "
                        "only click, double_click, right_click, done, or abort are allowed."
                    ),
                    "steps": executed_steps,
                }

            raw_x = payload.get("x")
            raw_y = payload.get("y")
            if (
                isinstance(raw_x, bool)
                or isinstance(raw_y, bool)
                or not isinstance(raw_x, (int, float))
                or not isinstance(raw_y, (int, float))
                or not math.isfinite(float(raw_x))
                or not math.isfinite(float(raw_y))
            ):
                return {
                    "ok": False,
                    "status": "aborted",
                    "error": "Vision response missing finite numeric x/y coordinates.",
                    "steps": executed_steps,
                }

            fx = float(raw_x)
            fy = float(raw_y)
            if fx < -50.0 or fx > 1050.0 or fy < -50.0 or fy > 1050.0:
                return {
                    "ok": False,
                    "status": "aborted",
                    "error": f"Normalized coordinates ({fx}, {fy}) out of [0, 1000] bounds.",
                    "steps": executed_steps,
                }

            x_norm = max(0.0, min(1000.0, fx))
            y_norm = max(0.0, min(1000.0, fy))
            screen_x, screen_y = map_normalized_point(x_norm, y_norm, geom)

            raw_label = str(payload.get("label") or goal).strip()
            label = (
                self.safety_guard.redact_text(raw_label)
                if self.safety_guard is not None
                else raw_label
            )

            app, refusal = self._target(screen_x, screen_y)
            if refusal:
                return {"ok": False, "status": "blocked", "error": refusal, "steps": executed_steps}

            approved, source = await self.confirm_mgr.request(
                tool_name="visual_click",
                summary=(
                    f"Step {step}/{self.max_steps}: {action} "
                    f"at ({screen_x:.1f}, {screen_y:.1f}) on display {geom.display_id}{app} — {label}"
                ),
                args_redacted={
                    "step": step,
                    "action": action,
                    "x": round(screen_x, 1),
                    "y": round(screen_y, 1),
                    "x_norm": round(x_norm, 1),
                    "y_norm": round(y_norm, 1),
                    "display_id": geom.display_id,
                    "label": label,
                },
                destructive=False,
            )
            if not approved:
                status = (
                    "timeout"
                    if source == "timeout"
                    else "cancelled"
                    if source == "cancelled"
                    else "denied"
                )
                return {
                    "ok": False,
                    "status": status,
                    "error": f"Click denied at step {step} ({source}).",
                    "steps": executed_steps,
                }

            # A window may have moved there since.
            now, refusal = self._target(screen_x, screen_y)
            if refusal or now != app:
                return {
                    "ok": False,
                    "status": "blocked",
                    "error": refusal or "Another app is at that place now, so nothing was clicked.",
                    "steps": executed_steps,
                }
            click_result = (
                await _maybe_await(self._click_fn(screen_x, screen_y, action))
                if self._click_fn is not None
                else _default_quartz_click(screen_x, screen_y, action)
            )
            if isinstance(click_result, dict) and "error" in click_result:
                return {
                    "ok": False,
                    "status": str(click_result.get("status") or "error"),
                    "error": str(click_result["error"]),
                    "steps": executed_steps,
                }

            executed_steps.append(
                {
                    "step": step,
                    "action": action,
                    "x": screen_x,
                    "y": screen_y,
                    "x_norm": x_norm,
                    "y_norm": y_norm,
                    "display_id": geom.display_id,
                    "label": label,
                }
            )

            if self.settle_delay_seconds > 0:
                await asyncio.sleep(self.settle_delay_seconds)

        return {
            "ok": False,
            "status": "max_steps_reached",
            "message": (
                f"Stopped after reaching the step cap of {self.max_steps} visual click steps."
            ),
            "steps": executed_steps,
        }

    def _target(self, x: float, y: float) -> tuple[str, str | None]:
        """Return the app at a point, for the card, and why it must not be clicked, if so."""
        if self._click_fn is not None:
            return "", None  # Nothing on this Mac is clicked.
        app, refusal = click_target(self.apps, x, y)
        return f" in {app.name}" if app is not None else "", refusal

    def _build_step_prompt(
        self, goal: str, step: int, executed_steps: list[dict[str, Any]]
    ) -> str:
        lines = [
            f"Goal: {goal}",
            f"Step {step} of {self.max_steps}.",
            (
                "Respond with JSON: "
                '{"action": "click"|"double_click"|"right_click", "x": 0..1000, "y": 0..1000, "label": "..."} '
                'or {"action": "done", "reason": "..."} or {"action": "abort", "reason": "..."}.'
            ),
        ]
        if executed_steps:
            history = "; ".join(
                f"step {s['step']} {s['action']} at ({s['x_norm']:.0f},{s['y_norm']:.0f}) [{s['label']}]"
                for s in executed_steps
            )
            lines.append(f"Previous clicks executed: {history}")
        return "\n".join(lines)
