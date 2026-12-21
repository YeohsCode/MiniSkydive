"""Measure occlusion from window geometry without reading screen contents."""

from itertools import pairwise

import AppKit
import Quartz as Q


def covered_fraction(bounds, rectangles):
    x, y, w, h = bounds
    boxes = []
    for l, t, width, height in rectangles:
        a, b = max(x, l), max(y, t)
        c, d = min(x + w, l + width), min(y + h, t + height)
        if c > a and d > b:
            boxes.append((a, b, c, d))
    edges = sorted({u for a, _, c, _ in boxes for u in (a, c)})
    area = 0
    for left, right in pairwise(edges):
        end = y
        for top, bottom in sorted((b, d) for a, b, c, d in boxes if a <= left < c):
            area += (right - left) * max(0, bottom - max(top, end))
            end = max(end, bottom)
    return area / (w * h)


def visibility(window):
    flags = (
        Q.kCGWindowListOptionOnScreenAboveWindow | Q.kCGWindowListExcludeDesktopElements
    )
    above = Q.CGWindowListCopyWindowInfo(flags, window.number)
    if above is None:
        raise ValueError("Window visibility unavailable")
    rects = []
    # A full-display Dock layer and menu-bar surfaces are not ordinary windows.
    # Geometry cannot distinguish opaque and transparent regions inside a window.
    for item in above:
        if (
            item["kCGWindowLayer"] > AppKit.NSFloatingWindowLevel
            or item.get("kCGWindowAlpha", 1) <= 0
        ):
            continue
        b = item["kCGWindowBounds"]
        rects.append((b["X"], b["Y"], b["Width"], b["Height"]))
    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return covered_fraction(window.bounds, rects), bool(
        front and front.processIdentifier() == window.pid
    )
