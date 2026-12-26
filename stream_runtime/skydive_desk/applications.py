"""Bind a user-dropped application to an installed instance on the private Mac."""

from dataclasses import dataclass
import inspect
import json
from pathlib import PurePosixPath
import re

from actions import BLOCKED_BUNDLES
from scenarios import INSPECT


ROOTS = ("/Applications", "/System/Applications")
RESTRICTED = frozenset(BLOCKED_BUNDLES) | {
    "com.apple.automator",
    "com.apple.backup.launcher",
    "com.apple.exposelauncher",
    "com.apple.finder",
    "com.apple.launchpad.launcher",
    "com.apple.passwords",
    "com.apple.screencontinuity",
    "com.apple.shortcuts",
    "com.apple.siri.launcher",
    "com.apple.systempreferences",
}


def valid_bundle(bundle):
    return (
        type(bundle) is str
        and len(bundle) <= 255
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)+", bundle) is not None
        and bundle.lower() not in RESTRICTED
    )


def installed(bundle, roots):
    """Runs on the guest. Resolve one regular, top-level bundle without executing it."""
    from pathlib import Path
    import plistlib

    matches = []
    for root in roots:
        for app in Path(root).glob("*.app"):
            try:
                if not app.is_dir() or app.resolve() != app:
                    continue
                plist = app / "Contents/Info.plist"
                if plist.resolve() != plist or not plist.is_file():
                    continue
                with plist.open("rb") as f:
                    info = plistlib.load(f)
                if (
                    isinstance(info, dict)
                    and info.get("CFBundleIdentifier") == bundle
                    and info.get("CFBundlePackageType") == "APPL"
                    and not info.get("LSUIElement")
                    and not info.get("LSBackgroundOnly")
                ):
                    matches.append(str(app))
            except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException):
                continue
    return matches[0] if len(matches) == 1 else None


def launch_code(bundle):
    if not valid_bundle(bundle):
        raise ValueError("不支持这个应用，请拖入普通应用")
    return (
        inspect.getsource(installed)
        + f"""
import json
path = installed({bundle!r}, {ROOTS!r})
if path:
    subprocess.run(['/usr/bin/open', '-a', path], check=True)
print(json.dumps(path))
"""
    )


def inspect_instance():
    return (
        INSPECT
        + """
print(json.dumps(dict(pid=front.processIdentifier(), path=str(front.bundleURL().path()),
                      regular=front.activationPolicy()==AppKit.NSApplicationActivationPolicyRegular,
                      window='error' not in result and win is not None and attr(win,'AXSubrole')!='AXSystemDialog')))
"""
    )


@dataclass(frozen=True)
class Instance:
    bundle: str
    path: str
    pid: int

    def __post_init__(self):
        path = PurePosixPath(self.path)
        if (
            not valid_bundle(self.bundle)
            or type(self.pid) is not int
            or self.pid <= 0
            or path.suffix != ".app"
            or str(path.parent) not in ROOTS
            or str(path) != self.path
        ):
            raise ValueError("无法核实独立桌面应用")

    @classmethod
    def from_focus(cls, bundle, path, output):
        status, process = (json.loads(line) for line in output.splitlines())
        if (
            status.get("bundle") == bundle
            and status.get("modal") is False
            and "error" not in status
            and process.get("regular") is True
            and process.get("window") is True
            and process.get("path") == path
        ):
            return cls(bundle, path, process["pid"])
        return None

    def guarded(self, action):
        # The frozen experiment's allowlist stays fixed. Additional guest apps
        # require a current user grant pinned to PID, bundle and installation path.
        return (
            INSPECT
            + f"""
import Quartz as q
if ("error" in result or result.get("bundle") != {self.bundle!r}
        or front.processIdentifier() != {self.pid}
        or str(front.bundleURL().path()) != {self.path!r}
        or front.activationPolicy() != AppKit.NSApplicationActivationPolicyRegular
        or win is None or result.get("modal") is not False
        or attr(win, "AXSubrole") == "AXSystemDialog"):
    sys.exit(77)
windows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID)
protected = ("UserNotificationCenter", "SecurityAgent", "CoreServicesUIAgent",
             "authorizationhost", "SecurityAgentHelper", "System Settings")
if (not windows or any(w.get("kCGWindowOwnerName") in protected for w in windows)
        or not any(w.get("kCGWindowOwnerPID") == {self.pid} and w.get("kCGWindowLayer") == 0
                   for w in windows)):
    sys.exit(77)
active = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if active is None or active.processIdentifier() != {self.pid} or not active.isActive():
    sys.exit(77)
"""
            + action
            + "\nprint('posted', flush=True)\n"
        )

    def hide_check(self):
        return f"item.processIdentifier() == {self.pid} and str(item.bundleURL().path()) == {self.path!r}"
