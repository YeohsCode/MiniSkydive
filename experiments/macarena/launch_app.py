"""Resolve an installed bundle in the guest, then launch it via Launch Services."""

import inspect
import re

from skydive_agent.actions.executor import resolve_app_name


def launch(name, blocked):
    # This function is sent as Python source to MacArena's guest controller.
    import re
    import subprocess
    import sys
    from pathlib import Path

    import AppKit

    def key(value):
        return re.sub(r"[ _-]+", "", value.casefold().removesuffix(".app"))

    folders = [
        Path(d)
        for d in (
            "/Applications",
            "/System/Applications",
            "/System/Library/CoreServices",
            "/Applications/Utilities",
            "/System/Applications/Utilities",
        )
    ]
    matches = {
        app.resolve()
        for folder in folders
        for app in folder.glob("*.app")
        if key(app.name) == key(name)
    }
    if len(matches) != 1:
        sys.exit(78)
    path = str(matches.pop())
    bundle = AppKit.NSBundle.bundleWithPath_(path)
    identifier = str(bundle.bundleIdentifier() or "").lower() if bundle else ""
    if not identifier or identifier in blocked:
        sys.exit(77)
    if subprocess.run(["/usr/bin/open", "-a", path], check=False).returncode:
        sys.exit(78)


def native_launch(value, blocked):
    name = resolve_app_name(value)
    if not re.fullmatch(r"[\w][\w .-]{0,67}", name) or re.search(
        r"terminal|iterm|console|script[ _-]*editor|automator|powershell|warp|ghostty|kitty",
        name,
        re.IGNORECASE,
    ):
        raise ValueError("Unsupported app")
    return "\n" + inspect.getsource(launch) + f"\nlaunch({name!r}, {blocked!r})\n"
