"""Move the actual AX window. All operations are bound to a process and a window."""

from dataclasses import dataclass
import asyncio

import AppKit as A
import ApplicationServices as X
import Quartz as Q

from helljumper.platforms.macos.desktop import attr, bounds, same_rect, windows, window_by_id
from skydive_agent.actions.executor import MAC_KEYCODES
from stream_decision.controls import KEYS, Protected

PPT = "com.microsoft.Powerpoint"
BLOCKED = {
    "com.apple.systempreferences",
    "com.apple.Terminal",
    "com.apple.Passwords",
    "com.apple.finder",
    "com.apple.loginwindow",
    "com.apple.SecurityAgent",
    "com.apple.ScriptEditor2",
    "ai.miniskydive.desk",
}
ALLOWED = KEYS | {
    "cmd+a",
    "cmd+z",
    "cmd+b",
    "cmd+i",
    "cmd+u",
    "cmd+f",
    "enter",
    "return",
    "shift+left",
    "shift+right",
}
PPT_KEYS = {"cmd+n", "cmd+d", "cmd+s", "cmd+shift+s", "cmd+return"}
FLAGS = {"cmd": Q.kCGEventFlagMaskCommand, "shift": Q.kCGEventFlagMaskShift}


def contains(area, rect):
    x, y, w, h = area
    a, b, c, d = rect
    return c > 0 and d > 0 and x <= a and y <= b and a + c <= x + w and b + d <= y + h


def place(area, rect):
    x, y, w, h = area
    rw, rh = min(w - 48, rect[2]), min(h - 72, rect[3])
    return (x + (w - rw) // 2, y + 40 + (h - 72 - rh) // 2, rw, rh)


def set_rect(root, rect):
    x, y, w, h = rect
    for key, kind, pair in [
        ("AXSize", X.kAXValueCGSizeType, (w, h)),
        ("AXPosition", X.kAXValueCGPointType, (x, y)),
    ]:
        current = bounds(root)
        if current and (current[2:] if key == "AXSize" else current[:2]) == pair:
            continue
        if X.AXUIElementSetAttributeValue(root, key, X.AXValueCreate(kind, pair)):
            raise Protected("窗口不允许移动或调整大小")


def focused(bundle):
    if not bundle or bundle in BLOCKED or not X.AXIsProcessTrusted():
        raise Protected("请检查应用和辅助功能授权")
    apps = A.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle)
    if len(apps) != 1 or apps[0].activationPolicy() != A.NSApplicationActivationPolicyRegular:
        raise Protected("请先打开一个普通应用窗口")
    app = apps[0]
    root = X.AXUIElementCreateApplication(app.processIdentifier())
    X.AXUIElementSetMessagingTimeout(root, 0.4)
    win = attr(root, "AXFocusedWindow")
    if (
        win is None
        or attr(win, "AXFullScreen")
        or attr(win, "AXMinimized")
        or attr(win, "AXModal")
        or attr(win, "AXSubrole") != "AXStandardWindow"
    ):
        raise Protected("请先选中普通窗口，关闭对话框并退出全屏")
    return app, root, win


def identify(pid, rect):
    matches = [w for w, _ in windows() if w.pid == pid and same_rect(rect, w.bounds)]
    if len(matches) != 1:
        raise Protected("无法唯一识别窗口")
    return matches[0]


@dataclass
class Target:
    bundle: str
    app: object
    root: object
    win: object
    original: tuple
    window: object

    @classmethod
    async def join(cls, bundle, display):
        display.validate()
        app, root, win = focused(bundle)
        before = bounds(win)
        initial = identify(app.processIdentifier(), before)
        if app.isActive() or attr(root, "AXFrontmost"):
            raise Protected("请先切回自己的工作窗口，再加入后台应用")
        try:
            set_rect(win, place(display.rect, before))
            await asyncio.sleep(0.25)
            display.validate()
            actual = identify(app.processIdentifier(), bounds(win))
            if actual.number != initial.number or not contains(display.rect, actual.bounds):
                raise Protected("移动未完成")
            return cls(bundle, app, root, win, before, actual)
        except BaseException:
            set_rect(win, before)
            raise

    def restore(self):
        if self.app.isTerminated() or not bounds(self.win):
            return
        if attr(self.win, "AXMinimized") or self.app.isHidden():
            # A user may hide a managed app. Do not unhide it during cleanup.
            if X.AXUIElementGetPid(self.win, None) != (0, self.window.pid):
                raise Protected("已无法确认隐藏窗口")
        elif window_by_id(self.window.number).pid != self.window.pid:
            raise Protected("窗口所有者已变更")
        set_rect(self.win, self.original)
        if not same_rect(bounds(self.win), self.original):
            raise Protected("窗口没有恢复到原位置")

    def verify(self, display):
        display.validate()
        pid = self.window.pid
        if (
            self.app.isTerminated()
            or self.app.isActive()
            or attr(self.root, "AXFrontmost")
            or str(self.app.bundleIdentifier()) != self.bundle
            or self.app.processIdentifier() != pid
            or attr(self.root, "AXFocusedWindow") != self.win
            or attr(self.win, "AXModal")
            or attr(self.win, "AXSheets")
            or not same_rect(bounds(self.win), self.window.bounds)
            or not contains(display.rect, self.window.bounds)
            or window_by_id(self.window.number) != self.window
        ):
            raise Protected("窗口、焦点或授权已变化，已停止输入")


def key_events(chord, bundle):
    if chord not in ALLOWED and not (bundle == PPT and chord in PPT_KEYS):
        raise Protected("不支持该按键")
    *mods, key = chord.split("+")
    flags = sum(FLAGS[m] for m in mods)
    return keys(MAC_KEYCODES[key], flags)


def keys(code, flags=0, text=None):
    source = Q.CGEventSourceCreate(Q.kCGEventSourceStatePrivate)
    for down in (True, False):
        e = Q.CGEventCreateKeyboardEvent(source, code, down)
        Q.CGEventSetFlags(e, flags)
        if text is not None:
            Q.CGEventKeyboardSetUnicodeString(e, len(text.encode("utf-16-le")) // 2, text)
        yield e


class Input:
    def __init__(self):
        self.clip = ""
        self.point = None

    def dispatch(self, target, cmd, check):
        check()
        a = cmd.args
        self.point = None

        def post(events):
            check()
            for e in events:
                Q.CGEventPostToPid(target.window.pid, e)

        if cmd.verb in ("click", "double_click", "scroll"):
            x, y, w, h = target.window.bounds
            u, v = a["x"], a["y"]
            if not (0 <= u < 1280 and 0 <= v < 800):
                raise Protected("点击范围无效")
            p = (x + int(u * w / 1280), y + int(v * h / 800))
            if p[1] < y + 24 and p[0] < x + 90:
                raise Protected("禁止点击系统窗口按钮")
            self.point = (u, v)
            err, hit = X.AXUIElementCopyElementAtPosition(target.root, *p, None)
            if (
                err
                or hit is None
                or X.AXUIElementGetPid(hit, None) != (0, target.window.pid)
                or attr(hit, "AXWindow") != target.win
            ):
                raise Protected("无法确认点击归属")
            if attr(hit, "AXSubrole") in (
                "AXCloseButton",
                "AXMinimizeButton",
                "AXZoomButton",
                "AXFullScreenButton",
            ):
                raise Protected("禁止操作窗口控制按钮")
            if cmd.verb == "scroll":
                action = "AXScrollDownByPage" if a["dy"] > 0 else "AXScrollUpByPage"
                cur = hit
                for _ in range(8):
                    check()
                    if not X.AXUIElementPerformAction(cur, action):
                        return "scroll"
                    cur = attr(cur, "AXParent")
                    if not cur or cur == target.win:
                        break
                raise Protected("控件不支持后台滚动")
            if attr(hit, "AXRole") in ("AXMenuItem", "AXMenuBarItem", "AXMenu", "AXLink"):
                raise Protected("暂不支持这个控件")
            for _ in range(2 if cmd.verb == "double_click" else 1):
                check()
                if X.AXUIElementPerformAction(hit, "AXPress"):
                    raise Protected("控件不支持后台按下")
            return "press_control"
        text = None
        if cmd.verb in ("press", "hotkey"):
            chord = "+".join(a["keys"]).replace("command+", "cmd+")
            if chord == "cmd+c":
                item = attr(target.root, "AXFocusedUIElement")
                if (
                    item is None
                    or attr(item, "AXWindow") != target.win
                    or attr(item, "AXSubrole") == "AXSecureTextField"
                ):
                    raise Protected("无法复制选区")
                value = attr(item, "AXSelectedText")
                if not value or len(value) > 4096:
                    raise Protected("请选择少量可复制文字")
                self.clip = str(value)
                return "copy"
            if chord == "cmd+v":
                text = self.clip
            else:
                post(key_events(chord, target.bundle))
                return "key"
        elif cmd.verb == "type":
            text = a["text"]
        if not text or len(text) > 4096 or any(ord(c) < 32 and c != "\n" for c in text):
            raise Protected("不支持此输入")
        return self.insert(target, text, post, check)

    def insert(self, target, text, post, check):
        item = attr(target.root, "AXFocusedUIElement")
        if not item or attr(item, "AXWindow") != target.win or attr(item, "AXSubrole") == "AXSecureTextField":
            raise Protected("请先选中可编辑的普通文本框")
        if X.AXUIElementIsAttributeSettable(item, "AXSelectedText", None) == (0, True):
            check()
            if X.AXUIElementSetAttributeValue(item, "AXSelectedText", text):
                raise Protected("文字未写入")
            return "replace_selection"
        if target.bundle != PPT:
            raise Protected("应用不支持后台插入")
        # The macOS event payload is bounded in UTF-16 code units.
        for i, line in enumerate(text.split("\n")):
            if i:
                post(keys(36))
            for j in range(0, len(line), 10):
                post(keys(0, text=line[j : j + 10]))
        return "type"
