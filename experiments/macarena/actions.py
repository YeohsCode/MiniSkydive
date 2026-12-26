"""Map parsed upstream actions to a restricted MacArena guest input vocabulary."""

import base64
import re
from urllib.parse import urlparse

BUTTONS = {"left", "right", "middle"}
# Check where text/keys will land in the disposable guest itself. An
# unsupported app may still have gained focus through a Dock or Finder click.
BLOCKED_BUNDLES = (
    "com.apple.terminal",
    "com.googlecode.iterm2",
    "com.apple.scripteditor2",
    "net.kovidgoyal.kitty",
    "com.mitchellh.ghostty",
    "dev.warp.warp-stable",
)
FOCUS_CHECK = (
    "import AppKit,sys; "
    "front=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication(); "
    "bundle=str(front.bundleIdentifier() or '').lower() if front else ''; "
    f"(bundle and bundle not in {BLOCKED_BUNDLES!r}) or sys.exit(77); "
)
KEYS = {
    "cmd": "command",
    "meta": "command",
    "ctrl": "control",
    "option": "alt",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
}


def paste(value):
    if not isinstance(value, str) or not value or len(value) > 8192 or "\0" in value:
        raise ValueError("Invalid text")
    encoded = base64.b64encode(value.encode()).decode("ascii")
    return f"import subprocess,base64; subprocess.run(['/usr/bin/pbcopy'],input=base64.b64decode('{encoded}'),check=True); pyautogui.hotkey('command','v',interval=0.05)"


def script(cmd, size, *, native=False, target_size=(1920, 1200)):
    a = cmd.args
    verb = cmd.verb

    def pos(suffix=""):
        x, y = int(a["x" + suffix]), int(a["y" + suffix])
        if not 0 <= x < size[0] or not 0 <= y < size[1]:
            raise ValueError("Pointer outside guest")
        return tuple(round(p * (dst - 1) / (src - 1)) for p, src, dst in zip((x, y), size, target_size, strict=True))

    if verb in (
        "click",
        "right_click",
        "double_click",
        "move",
        "scroll",
        "mouse_down",
        "mouse_up",
    ):
        x, y = pos()
        button = "right" if verb == "right_click" else a.get("button", "left")
        if button not in BUTTONS:
            raise ValueError("Unsupported button")
        if verb == "move":
            return f"pyautogui.moveTo({x},{y})"
        if verb == "scroll":
            dx, dy = int(a["dx"]), int(a["dy"])
            return f"import Quartz as Q; pyautogui.moveTo({x},{y}); time.sleep(0.05); Q.CGEventPost(Q.kCGHIDEventTap,Q.CGEventCreateScrollWheelEvent(None,Q.kCGScrollEventUnitPixel,2,{-dy},{-dx}))"
        if verb in ("mouse_down", "mouse_up"):
            op = "mouseDown" if verb == "mouse_down" else "mouseUp"
            return f"pyautogui.{op}({x},{y},button={button!r})"
        return f"pyautogui.click({x},{y},clicks={2 if verb == 'double_click' else 1},interval=0.08,button={button!r})"
    if verb == "drag":
        x, y = pos("1")
        tx, ty = pos("2")
        return f"pyautogui.moveTo({x},{y}); pyautogui.dragTo({tx},{ty},duration=0.5)"
    if verb == "type":
        if re.fullmatch(
            r"\s*(?:terminal|iterm2?|script editor|powershell)(?:\.app)?\s*",
            a["text"],
            re.IGNORECASE,
        ):
            raise ValueError("Shell launch is outside the GUI protocol")
        return FOCUS_CHECK + paste(a["text"])
    if verb in ("press", "hotkey"):
        keys = [KEYS.get(k.lower(), k.lower()) for k in a["keys"]]
        if "command" in keys and "space" in keys:
            raise ValueError("Use open_app for application launch")
        if not 1 <= len(keys) <= 5 or any(
            not re.fullmatch(r"[a-z0-9_]{1,18}|[ -~]", k) for k in keys
        ):
            raise ValueError("Invalid keys")
        if len(keys) == 1:
            return FOCUS_CHECK + f"pyautogui.press({keys[0]!r})"
        return FOCUS_CHECK + f"pyautogui.hotkey(*{keys!r},interval=0.05)"
    if verb in ("open_app", "open_url"):
        value = a["text"].strip()
        if native and verb == "open_app":
            from launch_app import native_launch

            return native_launch(value, BLOCKED_BUNDLES)
        if verb == "open_app" and (
            not re.fullmatch(r"[\w .-]{1,68}", value)
            or re.search(
                r"terminal|iterm|console|script editor|automator|powershell",
                value,
                re.IGNORECASE,
            )
        ):
            raise ValueError("Unsupported app")
        if verb == "open_url" and urlparse(value).scheme not in ("http", "https"):
            raise ValueError("Invalid URL")
        return (
            "pyautogui.hotkey('command','space',interval=0.07); time.sleep(0.6); "
            + paste(value)
            + "; time.sleep(0.65); pyautogui.press('enter')"
        )
    raise ValueError("Unsupported guest action")
