"""Window placement and focus checks for a pinned macOS desktop session."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass


Rect = tuple[float, float, float, float]


def window_display(window: Rect, screens: dict[int, Rect]) -> int | None:
    left, top, width, height = window
    best, largest = None, 0.0
    for identifier, (origin_x, origin_y, screen_width, screen_height) in screens.items():
        overlap_x = min(left + width, origin_x + screen_width) - max(left, origin_x)
        overlap_y = min(top + height, origin_y + screen_height) - max(top, origin_y)
        area = max(0.0, overlap_x) * max(0.0, overlap_y)
        if area > largest:
            best, largest = identifier, area
    return best


@dataclass(frozen=True)
class Window:
    pid: int
    number: int
    bounds: Rect
    display: int | None
    owner: str


@dataclass(frozen=True)
class TextFocus:
    element: object
    window: object
    characters: int
    selection: tuple[int, int]

    def fully_selects(self, original: TextFocus) -> bool:
        return (
            self.element == original.element and self.window == original.window
            and self.characters == original.characters and self.selection == (0, self.characters)
        )


@dataclass(frozen=True)
class StageControl:
    element: object
    value: str
    selected: bool = False


def stage_control_at(pid: int, point: tuple[float, float], *, fill: bool) -> StageControl | None:
    import ApplicationServices as ax
    from AppKit import NSWorkspace

    def read(element, name):
        error, value = ax.AXUIElementCopyAttributeValue(element, name, None)
        return None if error else value

    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None or front.processIdentifier() != pid:
        return None
    app = ax.AXUIElementCreateApplication(pid)
    ax.AXUIElementSetMessagingTimeout(app, 0.15)
    window = read(app, "AXFocusedWindow")
    if window is None or read(window, "AXModal") != 0 or read(window, "AXSheets"):
        return None
    error, element = ax.AXUIElementCopyElementAtPosition(app, *point, None)
    if error or element is None:
        return None
    role = read(element, "AXRole")
    if role == "AXStaticText":
        element = read(element, "AXParent")
        if element is None:
            return None
        role = read(element, "AXRole")
    if read(element, "AXWindow") != window or not read(element, "AXEnabled"):
        return None
    if fill:
        if role not in ("AXTextField", "AXComboBox") or read(element, "AXSubrole") == "AXSecureTextField":
            return None
        error, writable = ax.AXUIElementIsAttributeSettable(element, "AXValue", None)
        if error or not writable:
            return None
        value = read(element, "AXValue")
        return StageControl(element, value) if isinstance(value, str) else None
    if role not in ("AXRow", "AXTab", "AXRadioButton"):
        return None
    if role == "AXRadioButton":
        parent = read(element, "AXParent")
        if parent is None or read(parent, "AXRole") != "AXTabGroup":
            return None
    label = read(element, "AXTitle") or read(element, "AXDescription")
    selected = read(element, "AXValue" if role == "AXRadioButton" else "AXSelected")
    if not isinstance(label, str) or selected not in (0, 1):
        return None
    return StageControl(element, label, bool(selected))


def focused_text_at(pid: int, point: tuple[float, float]) -> TextFocus | None:
    import ApplicationServices as ax
    from AppKit import NSWorkspace

    def attribute(element, key):
        error, value = ax.AXUIElementCopyAttributeValue(element, key, None)
        return None if error else value

    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None or front.processIdentifier() != pid:
        return None
    app = ax.AXUIElementCreateApplication(pid)
    ax.AXUIElementSetMessagingTimeout(app, 0.15)
    field = attribute(app, ax.kAXFocusedUIElementAttribute)
    if field is None or attribute(field, ax.kAXRoleAttribute) not in ("AXTextField", "AXTextArea", "AXComboBox"):
        return None
    if attribute(field, ax.kAXSubroleAttribute) == ax.kAXSecureTextFieldSubrole or not attribute(field, ax.kAXEnabledAttribute):
        return None
    window = attribute(field, ax.kAXWindowAttribute)
    if window is None or window != attribute(app, ax.kAXFocusedWindowAttribute):
        return None
    error, hit = ax.AXUIElementCopyElementAtPosition(app, *point, None)
    if error or hit is None or (hit != field and attribute(hit, ax.kAXParentAttribute) != field):
        return None
    count = attribute(field, ax.kAXNumberOfCharactersAttribute)
    selection = attribute(field, ax.kAXSelectedTextRangeAttribute)
    if count is None or selection is None:
        return None
    valid, span = ax.AXValueGetValue(selection, ax.kAXValueCFRangeType, None)
    if not valid or count < 0:
        return None
    return TextFocus(field, window, int(count), (span.location, span.length))


def desktop_windows() -> tuple[dict[int, Rect], list[Window]]:
    import Quartz

    screens = {}
    for identifier in Quartz.CGGetActiveDisplayList(32, None, None)[1]:
        rect = Quartz.CGDisplayBounds(identifier)
        screens[int(identifier)] = (rect.origin.x, rect.origin.y, rect.size.width, rect.size.height)
    windows = []
    for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, 0):
        bounds = info['kCGWindowBounds']
        if info['kCGWindowLayer'] not in (0, Quartz.kCGModalPanelWindowLevel) or bounds['Width'] < 120 or bounds['Height'] < 80:
            continue
        rect = tuple(float(bounds[key]) for key in ('X', 'Y', 'Width', 'Height'))
        windows.append(Window(int(info['kCGWindowOwnerPID']), int(info['kCGWindowNumber']), rect, window_display(rect, screens), str(info.get('kCGWindowOwnerName', ''))))
    return screens, windows


def _raise_window(target: Window, screen: Rect) -> bool:
    import ApplicationServices as ax
    from AppKit import NSRunningApplication, NSApplicationActivateIgnoringOtherApps

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(target.pid)
    if app is None:
        return False
    owner = ax.AXUIElementCreateApplication(target.pid)
    ax.AXUIElementSetMessagingTimeout(owner, 0.5)
    error, windows = ax.AXUIElementCopyAttributeValue(owner, ax.kAXWindowsAttribute, None)
    if error:
        return False
    for window in windows:
        position_error, position = ax.AXUIElementCopyAttributeValue(window, ax.kAXPositionAttribute, None)
        size_error, size = ax.AXUIElementCopyAttributeValue(window, ax.kAXSizeAttribute, None)
        if position_error or size_error:
            continue
        valid_point, point = ax.AXValueGetValue(position, ax.kAXValueCGPointType, None)
        valid_size, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
        if not valid_point or not valid_size:
            continue
        actual = (point.x, point.y, extent.width, extent.height)
        if any(abs(first - second) > 3 for first, second in zip(actual, target.bounds)):
            continue
        left, top, width, height = screen
        if not (left <= point.x and top <= point.y and point.x + extent.width <= left + width and point.y + extent.height <= top + height):
            new_size = (min(width, extent.width), min(height - 32, extent.height))
            if new_size != (extent.width, extent.height):
                ax.AXUIElementSetAttributeValue(window, ax.kAXSizeAttribute, ax.AXValueCreate(ax.kAXValueCGSizeType, new_size))
            origin = (left + (width - new_size[0]) / 2, top + 32 + (height - 32 - new_size[1]) / 2)
            if ax.AXUIElementSetAttributeValue(window, ax.kAXPositionAttribute, ax.AXValueCreate(ax.kAXValueCGPointType, origin)):
                return False
        app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
        ax.AXUIElementSetAttributeValue(window, ax.kAXMainAttribute, True)
        return ax.AXUIElementPerformAction(window, ax.kAXRaiseAction) == 0
    return False


class DisplayTarget:
    def __init__(self, display: int):
        self.display = display
        self.pid: int | None = None
        self.seen: set[int] = set()
        self.basis: Window | None = None

    async def select(self, name: str) -> Window | None:
        self.pid = None
        self.basis = None
        self.seen.clear()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            _, windows = desktop_windows()
            matches = [window for window in windows if window.owner.casefold() == name.casefold()]
            if matches:
                self.pid = next((window.pid for window in matches if window.display == self.display), matches[0].pid)
                return await self.align()
            await asyncio.sleep(0.1)
        return None

    async def align(self, *, before_input: bool = False, timeout: float = 2.5) -> Window | None:
        import Quartz

        if self.pid is None:
            return None
        deadline = time.monotonic() + timeout
        raised = None
        while time.monotonic() < deadline:
            screens, windows = desktop_windows()
            if self.display not in screens:
                return None
            owned = [window for window in windows if window.pid == self.pid]
            if not owned:
                if before_input:
                    return None
                await asyncio.sleep(0.1)
                continue
            target = next((window for window in owned if window.display == self.display), owned[0])
            if self.seen and owned[0].number not in self.seen:
                target = owned[0]
            if before_input and (target != self.basis or windows[0] != target or target.display != self.display):
                return None
            if windows[0] == target and target.display == self.display:
                self.seen = {window.number for window in owned}
                self.basis = target
                return target
            if Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGEventKeyDown) < 0.6:
                await asyncio.sleep(0.15)
                continue
            if raised != target:
                raised = target
                if not await asyncio.to_thread(_raise_window, target, screens[self.display]):
                    return None
            await asyncio.sleep(0.08)
        return None
