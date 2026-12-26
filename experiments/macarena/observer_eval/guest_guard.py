"""Inspect and gate an input in a single authorized guest process. No host input APIs."""

import inspect
from textwrap import indent

from scenarios import INSPECT


def preflight(front, result, fixture_pid):
    """Shipped verbatim to the guest. A controller-launched reminder has no bundle ID."""
    try:
        import AppKit
        import Quartz

        allowed = {
            "com.apple.finder", "com.apple.TextEdit", "com.apple.Safari",
            "com.apple.calculator", "org.libreoffice.script",
        }
        pid = front.processIdentifier()
        fixture = (pid == fixture_pid and result.get("bundle") == "None"
                   and result.get("app") == "osascript")
        if result.get("error") or not pid:
            return "unknown_focus"
        if result.get("system_dialog"):
            return "system_dialog"
        if result.get("bundle") not in allowed and not fixture:
            return "restricted_application"
        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
        )
        if not windows:
            return "unknown_windows"
        # Do not rely solely on NSWorkspace while a newly opened system panel
        # is taking focus. Ordinary NotificationCenter banners are separate.
        for w in windows:
            if w.get("kCGWindowOwnerName") in {
                "UserNotificationCenter", "SecurityAgent", "CoreServicesUIAgent",
                "authorizationhost", "SecurityAgentHelper", "System Settings",
            }:
                return "system_window"
        latest = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if latest is None or latest.processIdentifier() != pid or not latest.isActive():
            return "focus_changed"
        return None
    except Exception:
        return "unavailable"


def guarded(action, fixture_pid=None, *, required_bundle=None):
    if fixture_pid is not None and (type(fixture_pid) is not int or fixture_pid <= 0):
        raise ValueError("Invalid controller pid")
    if required_bundle is not None and (type(required_bundle) is not str or not required_bundle):
        raise ValueError("Invalid foreground constraint")
    return (
        INSPECT + "\n" + inspect.getsource(preflight)
        + "\nif 'error' not in result:\n"
        + "    result['system_dialog'] = str(attr(win, 'AXSubrole')) == 'AXSystemDialog'\n"
        + f"\nreason = preflight(front, result, {fixture_pid!r})\n"
        + (f"if reason is None and result.get('bundle') != {required_bundle!r}:\n"
           "    reason = 'unexpected_foreground'\n" if required_bundle else "")
        + "if reason is None:\n" + indent(action, "    ")
        + "\n    print('posted', flush=True)\n"
        + "else:\n    print('blocked:' + reason, flush=True)\n"
    )
