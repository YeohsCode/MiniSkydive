"""Validate window identity and focus. Never enumerate controls."""

from dataclasses import dataclass

import ApplicationServices as AX
import Quartz as Q


@dataclass(frozen=True)
class Window:
    number: int
    pid: int
    bounds: tuple[float, float, float, float]


def windows():
    flags = Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements
    for info in Q.CGWindowListCopyWindowInfo(flags, Q.kCGNullWindowID):
        if info.get("kCGWindowLayer") != 0:
            continue
        b = info["kCGWindowBounds"]
        if b["Width"] < 1 or b["Height"] < 1:
            continue
        yield (
            Window(
                int(info["kCGWindowNumber"]),
                int(info["kCGWindowOwnerPID"]),
                (b["X"], b["Y"], b["Width"], b["Height"]),
            ),
            str(info.get("kCGWindowOwnerName", "")),
        )


def window_by_id(number):
    for window, _ in windows():
        if window.number == number:
            return window
    raise ValueError("Window closed or no longer on screen")


def attr(element, key):
    error, value = AX.AXUIElementCopyAttributeValue(element, key, None)
    return None if error else value


def bounds(element):
    origin = attr(element, "AXPosition")
    size = attr(element, "AXSize")
    if origin is None or size is None:
        return None
    ok1, point = AX.AXValueGetValue(origin, AX.kAXValueCGPointType, None)
    ok2, dims = AX.AXValueGetValue(size, AX.kAXValueCGSizeType, None)
    if ok1 and ok2:
        return (*point, *dims)
    return None


def same_rect(a, b):
    return a is not None and all(abs(x - y) <= 1 for x, y in zip(a, b, strict=True))


def root_for(window):
    if not AX.AXIsProcessTrusted():
        raise PermissionError("Accessibility permission unavailable")
    app = AX.AXUIElementCreateApplication(window.pid)
    AX.AXUIElementSetMessagingTimeout(app, 0.4)
    matches = [
        w for w in attr(app, "AXWindows") or [] if same_rect(bounds(w), window.bounds)
    ]
    if len(matches) != 1:
        raise LookupError("No unique accessible window matches these bounds")
    return app, matches[0]


KEYS = {
    "enter": (36, 0),
    "select_all": (0, Q.kCGEventFlagMaskCommand),
    "backspace": (51, 0),
    "find": (3, Q.kCGEventFlagMaskCommand),
    "location": (37, Q.kCGEventFlagMaskCommand),
    "escape": (53, 0),
    "tab": (48, 0),
    "back_tab": (48, Q.kCGEventFlagMaskShift),
    "next_tab": (48, Q.kCGEventFlagMaskControl),
    "page_up": (116, Q.kCGEventFlagMaskSecondaryFn),
    "page_down": (121, Q.kCGEventFlagMaskSecondaryFn),
}


def require_focus(window, app, root, *, background=False):
    if (
        window_by_id(window.number) != window
        or (not background and not attr(app, "AXFrontmost"))
        or attr(app, "AXFocusedWindow") != root
        or not same_rect(bounds(root), window.bounds)
    ):
        raise ValueError("Target window is not focused or has moved")
