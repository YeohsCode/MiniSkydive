"""Post real keyboard/mouse events to one explicitly selected macOS window.

No accessibility control lookup or text setter is used. A posted event is not
proof of an application change; subsequent video must confirm its effect.
"""

import asyncio

import Quartz as Q

from .desktop import KEYS, require_focus, root_for, window_by_id


async def dispatch(window, command, *, background=False):
    if window_by_id(window.number) != window:
        raise ValueError("Selected window moved or closed")
    app, root = root_for(window)
    require_focus(window, app, root, background=background)
    if not Q.CGPreflightPostEventAccess():
        raise PermissionError("Posting input events unavailable")
    source = Q.CGEventSourceCreate(Q.kCGEventSourceStateHIDSystemState)

    def post(event):
        require_focus(window, app, root, background=background)
        Q.CGEventPostToPid(window.pid, event)

    verb, _, args = command.partition(" ")
    if verb in ("CLICK", "RIGHT_CLICK", "DOUBLE_CLICK"):
        values = args.split()
        if len(values) != 2 or any(
            not v.isascii() or not v.isdigit() or not 0 <= int(v) <= 1000
            for v in values
        ):
            raise ValueError("Invalid click coordinates")
        left, top, width, height = window.bounds
        point = (
            left + int(values[0]) * (width - 1) / 1000,
            top + int(values[1]) * (height - 1) / 1000,
        )
        right = verb == "RIGHT_CLICK"
        button = Q.kCGMouseButtonRight if right else Q.kCGMouseButtonLeft
        kinds = (
            (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp)
            if right
            else (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp)
        )
        for count in range(1, 3 if verb == "DOUBLE_CLICK" else 2):
            for kind in kinds:
                event = Q.CGEventCreateMouseEvent(source, kind, point, button)
                Q.CGEventSetIntegerValueField(event, Q.kCGMouseEventClickState, count)
                post(event)
                await asyncio.sleep(0.01)
    elif verb == "TYPE":
        if not args or not args.isprintable() or len(args) > 512:
            raise ValueError("Invalid printable text")
        for pressed in (True, False):
            event = Q.CGEventCreateKeyboardEvent(source, 0, pressed)
            Q.CGEventKeyboardSetUnicodeString(
                event, len(args.encode("utf-16-le")) // 2, args
            )
            post(event)
    elif command in (
        "PRESS enter",
        "PRESS escape",
        "PRESS tab",
        "PRESS backspace",
        "HOTKEY cmd+a",
        "HOTKEY cmd+f",
        "HOTKEY shift+tab",
    ):
        key = {
            "PRESS enter": "enter",
            "PRESS escape": "escape",
            "PRESS tab": "tab",
            "PRESS backspace": "backspace",
            "HOTKEY cmd+a": "select_all",
            "HOTKEY cmd+f": "find",
            "HOTKEY shift+tab": "back_tab",
        }[command]
        code, flags = KEYS[key]
        for pressed in (True, False):
            event = Q.CGEventCreateKeyboardEvent(source, code, pressed)
            Q.CGEventSetFlags(event, flags)
            post(event)
            await asyncio.sleep(0.01)
    elif command in ("SCROLL UP", "SCROLL DOWN"):
        event = Q.CGEventCreateScrollWheelEvent(
            source, Q.kCGScrollEventUnitPixel, 1, 400 if args == "UP" else -400
        )
        x, y, w, h = window.bounds
        Q.CGEventSetLocation(event, (x + w / 2, y + h / 2))
        post(event)
    else:
        return "unsupported_action"
    return "input_posted"
