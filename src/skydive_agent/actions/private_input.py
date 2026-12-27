"""Window-local pointer and in-memory clipboard. No foreground input fallback."""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import replace

from ..types import ActionCommand, ActionResult, ScreenFrame
from .desktop_facts import _ax_attr
from .display_target import Rect, Window, desktop_windows


def _bounds(element) -> Rect | None:
    import ApplicationServices as ax

    position = _ax_attr(element, "AXPosition")
    size = _ax_attr(element, "AXSize")
    if position is None or size is None:
        return None
    has_point, point = ax.AXValueGetValue(position, ax.kAXValueCGPointType, None)
    has_size, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
    if has_point and has_size:
        return point.x, point.y, extent.width, extent.height
    return None


def _check_background(window: Window) -> None:
    from AppKit import NSWorkspace

    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None or front.processIdentifier() == window.pid or window not in desktop_windows()[1]:
        raise ValueError("private_window_busy_or_changed")


def _control(window: Window, point: tuple[float, float]):
    import ApplicationServices as ax

    _check_background(window)
    app = ax.AXUIElementCreateApplication(window.pid)
    ax.AXUIElementSetMessagingTimeout(app, 0.15)
    matches = [root for root in _ax_attr(app, "AXWindows") or [] if _bounds(root) == window.bounds]
    if len(matches) != 1 or _ax_attr(matches[0], "AXSheets") or _ax_attr(matches[0], "AXModal"):
        raise ValueError("private_window_unverified")
    root = matches[0]
    pending = deque(_ax_attr(root, "AXChildren") or [])
    hits = []
    deadline = time.monotonic() + 0.5
    for _ in range(256):
        if not pending or time.monotonic() > deadline:
            break
        element = pending.popleft()
        bounds = _bounds(element)
        if bounds:
            left, top, width, height = bounds
            if not (left <= point[0] < left + width and top <= point[1] < top + height):
                continue
        role = _ax_attr(element, "AXRole")
        if bounds and role in {"AXTextField", "AXTextArea", "AXCheckBox"}:
            if (_ax_attr(element, "AXWindow") != root or not _ax_attr(element, "AXEnabled")
                    or _ax_attr(element, "AXSubrole") == "AXSecureTextField" or _ax_attr(element, "AXProtectedContent")):
                raise ValueError("private_control_blocked")
            hits.append((element, role))
        else:
            pending.extend(_ax_attr(element, "AXChildren") or [])
    if pending or len(hits) != 1:
        raise ValueError("private_control_unverified")
    _check_background(window)
    return hits[0]


class PrivateWindowInput:
    """One session, explicitly bound background windows and window-local frames."""

    def __init__(self, window: Window, *additional: Window):
        self.windows = (window, *additional)
        self._clipboard: str | None = None
        self._bind(window)

    def _bind(self, window: Window) -> None:
        self.window = window
        self.pointer: tuple[float, float] | None = None
        self._field = None
        self._selected_value: str | None = None

    def clear(self) -> None:
        self._clipboard = None
        self._bind(self.windows[0])

    def facts(self) -> str:
        kind = "text" if self._clipboard is not None else "empty"
        return (f"Private clipboard: {kind}. Window-only pointer; click selects a text field or toggles a checkbox. "
                "Cmd+A selects the whole field, Cmd+C copies the whole field, Cmd+V inserts private text. "
                "No system shortcuts, app activation, image paste or context menus.")

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        started = time.monotonic()
        error = None
        try:
            if cmd.verb in {"click", "move"}:
                self._bind(self.window)
            if tuple(cmd.args.get("keys", [])) == ("cmd", "c"):
                self._clipboard = None
            if cmd.verb in {"click", "move"} and len(self.windows) > 1:
                if frame is None or frame.width % len(self.windows):
                    raise ValueError("private_invalid_layout")
                tile_width = frame.width // len(self.windows)
                index, offset = divmod(cmd.args["x"], tile_width)
                if not 0 <= index < len(self.windows):
                    raise ValueError("private_invalid_point")
                self._bind(self.windows[index])
                cmd_local = replace(cmd, args={**cmd.args, "x": offset})
                await asyncio.to_thread(self._apply, cmd_local, replace(frame, width=tile_width))
            else:
                await asyncio.to_thread(self._apply, cmd, frame)
        except ValueError as exc:
            error = str(exc) if str(exc).startswith("private_") else "private_input_invalid"
        except Exception:
            error = "private_input_unavailable"
        if error:
            self._bind(self.window)
        return ActionResult(cmd, ok=not error, error=error, elapsed_ms=(time.monotonic() - started) * 1000)

    def _apply(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        import ApplicationServices as ax

        if cmd.verb in {"noop", "say", "done", "escalate", "wait"}:
            return
        if cmd.verb in {"move", "click"}:
            horizontal, vertical = cmd.args["x"], cmd.args["y"]
            if (frame is None or not 0 <= horizontal < frame.width or not 0 <= vertical < frame.height
                    or cmd.args.get("button", "left") != "left"):
                raise ValueError("private_invalid_point")
            _check_background(self.window)
            left, top, width, height = self.window.bounds
            self.pointer = left + width * horizontal / frame.width, top + height * vertical / frame.height
            if cmd.verb == "move":
                return
            element, role = _control(self.window, self.pointer)
            if role == "AXCheckBox":
                if ax.AXUIElementPerformAction(element, "AXPress"):
                    raise ValueError("private_press_failed")
            else:
                self._field = element
            return
        keys = tuple(cmd.args.get("keys", []))
        if cmd.verb != "type" and (cmd.verb not in {"hotkey", "press"} or keys not in {
            ("cmd", "a"), ("cmd", "c"), ("cmd", "v"),
        }):
            raise ValueError("private_action_unsupported")
        if self._field is None or self.pointer is None:
            raise ValueError("private_no_field")
        element, role = _control(self.window, self.pointer)
        if element != self._field or role not in {"AXTextField", "AXTextArea"}:
            raise ValueError("private_control_changed")
        value = _ax_attr(element, "AXValue")
        if not isinstance(value, str):
            raise ValueError("private_field_unreadable")
        if keys == ("cmd", "a"):
            self._selected_value = value
            return
        if self._selected_value is not None and value != self._selected_value:
            raise ValueError("private_selection_changed")
        if keys == ("cmd", "c"):
            self._clipboard = value
            return
        text = self._clipboard if keys == ("cmd", "v") else cmd.args["text"]
        if text is None:
            raise ValueError("private_clipboard_empty")
        if value and self._selected_value is None:
            raise ValueError("private_select_before_replace")
        self._selected_value = None
        _check_background(self.window)
        if ax.AXUIElementSetAttributeValue(element, "AXValue", text) or _ax_attr(element, "AXValue") != text:
            raise ValueError("private_write_unverified")
