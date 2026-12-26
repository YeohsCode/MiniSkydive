"""Post text without reading, replacing or later restoring the user's clipboard."""
from __future__ import annotations

import time
from typing import Callable


def unicode_chunks(text: str) -> list[tuple[str, int]]:
    """Keep extended graphemes intact across Quartz's UTF-16 event boundary."""
    raw = text.encode("utf-16-le")
    if len(raw) <= 32:
        return [(text, len(raw) // 2)] if text else []
    from Foundation import NSString

    value = NSString.stringWithString_(text)
    total = len(raw) // 2
    chunks = []
    start = 0
    while start < total:
        end = min(start + 16, total)
        if end < total:
            end = value.rangeOfComposedCharacterSequenceAtIndex_(end).location
            # NSString treats CR and LF as separate characters, even when
            # the pair represents a single line ending.
            if raw[2 * end - 2:2 * end + 2] == b"\r\0\n\0":
                end -= 1
        if end <= start:
            raise ValueError("One character exceeds the macOS input event budget")
        chunks.append((raw[2 * start:2 * end].decode("utf-16-le"), end - start))
        start = end
    return chunks


def _focused_element():
    import ApplicationServices as ax
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        raise RuntimeError("Cannot verify the foreground application")
    pid = app.processIdentifier()
    error, target = ax.AXUIElementCopyAttributeValue(
        ax.AXUIElementCreateApplication(pid), "AXFocusedUIElement", None,
    )
    if error or target is None:
        raise RuntimeError("Cannot verify the focused input target")
    return pid, target


def type_unicode(text: str, tag: int, *, cancelled: Callable[[], bool] | None = None) -> None:
    import Quartz as q

    # Validate the complete string before the first key down.
    chunks = unicode_chunks(text)
    target = _focused_element() if len(chunks) > 1 else None
    for index, (chunk, size) in enumerate(chunks):
        if cancelled and cancelled():
            return
        if index and _focused_element() != target:
            raise RuntimeError("Input focus changed while typing")
        down = q.CGEventCreateKeyboardEvent(None, 0, True)
        up = q.CGEventCreateKeyboardEvent(None, 0, False)
        if down is None or up is None:
            raise RuntimeError("Could not create a macOS text event pair")
        for event in (down, up):
            q.CGEventSetIntegerValueField(event, q.kCGEventSourceUserData, tag)
            q.CGEventSetFlags(event, 0)
            q.CGEventKeyboardSetUnicodeString(event, size, chunk)
        if cancelled and cancelled():
            return
        q.CGEventPost(q.kCGHIDEventTap, down)
        try:
            time.sleep(.006)
        finally:
            q.CGEventPost(q.kCGHIDEventTap, up)
        time.sleep(.01)
