"""Move the actual AX window. All operations are bound to a process and a window."""

from dataclasses import dataclass
import asyncio
import re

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
    "enter",
    "return",
    "shift+left",
    "shift+right",
}
PPT_KEYS = {"cmd+d", "cmd+s", "cmd+shift+n", "cmd+return"}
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


def blocked_dialog(win):
    # PowerPoint may expose a modal save sheet as a direct child only.
    return bool(
        attr(win, "AXModal")
        or attr(win, "AXSheets")
        or any(attr(child, "AXRole") == "AXSheet" for child in attr(win, "AXChildren") or ())
    )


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
        or blocked_dialog(win)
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
    allow_startup: bool = False

    @classmethod
    async def join(cls, bundle, display, *, allow_startup=False):
        display.validate()
        app, root, win = focused(bundle)
        # Office may show a newly created document on the main display
        # before its AX window can be moved, even while marked hidden.
        if (
            bundle == PPT
            and not allow_startup
            and not attr(win, "AXDocument")
            and not any(attr(child, "AXRole") == "AXSplitGroup" for child in attr(win, "AXChildren") or ())
        ):
            raise Protected("请先打开 PowerPoint 文稿，再将文稿窗口加入工作区")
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
            return cls(bundle, app, root, win, before, actual, allow_startup)
        except BaseException:
            set_rect(win, before)
            raise

    def sole_window(self, win):
        # Office may expose its title-bar controls as a child-sized AXDialog.
        # Only tolerate non-modal overlays inside the focused document.
        items = list(attr(self.root, "AXWindows") or [])
        rect = bounds(win)
        return bool(
            rect
            and win in items
            and attr(self.root, "AXFocusedWindow") == win
            and all(
                w == win
                or (
                    attr(w, "AXSubrole") == "AXDialog"
                    and not attr(w, "AXModal")
                    and not attr(w, "AXDocument")
                    and not attr(w, "AXSheets")
                    and bounds(w)
                    and contains(rect, bounds(w))
                )
                for w in items
            )
        )

    def is_gallery(self):
        return (
            self.bundle == PPT
            and not attr(self.win, "AXDocument")
            and self.sole_window(self.win)
            and any(
                attr(t, "AXTitle") in ("New", "新建") and attr(t, "AXValue")
                for c in attr(self.win, "AXChildren") or []
                if attr(c, "AXRole") == "AXTabGroup"
                for t in attr(c, "AXChildren") or []
            )
        )

    async def press_gallery(self, button, display):
        self.verify(display)
        if not self.allow_startup or not self.is_gallery() or self.app.isHidden():
            raise Protected("模板库已变化")
        if X.AXUIElementSetAttributeValue(self.root, "AXHidden", True):
            raise Protected("无法隐藏启动窗口")
        await asyncio.sleep(0.22)
        display.validate()
        if (
            not self.app.isHidden()
            or self.app.isActive()
            or attr(self.root, "AXFrontmost")
            or not self.is_gallery()
            or attr(button, "AXWindow") != self.win
            or X.AXUIElementGetPid(button, None) != (0, self.window.pid)
        ):
            raise Protected("模板库授权已变化")
        # A disappearing template may return an error after starting a document.
        # Never repeat this gesture, even for a double click.
        error = X.AXUIElementPerformAction(button, "AXPress")
        if error:
            raise PressPending(error)

    async def follow_blank(self, display):
        # Only the first untitled presentation replacing the sole New gallery
        # in this exact process can inherit the grant. No saved document.
        for _ in range(30):
            display.validate()
            if self.app.isActive() or self.app.isTerminated() or attr(self.root, "AXFrontmost"):
                raise Protected("PowerPoint 已切换到前台或退出")
            new = attr(self.root, "AXFocusedWindow")
            if new and new != self.win and self.sole_window(new):
                if attr(new, "AXDocument") or blocked_dialog(new):
                    raise Protected("新窗口不是未保存的普通文稿")
                if (
                    re.fullmatch(r"(?:Presentation|演示文稿) ?[0-9]+", str(attr(new, "AXTitle")))
                    and attr(new, "AXSubrole") == "AXStandardWindow"
                    and not attr(new, "AXEdited")
                    and X.AXUIElementGetPid(new, None) == (0, self.window.pid)
                    and bounds(new)
                ):
                    before = bounds(new)
                    hidden = self.app.isHidden()
                    # Place via the just-validated AX identity before waiting for
                    # the window to become visible. Office can unhide itself.
                    set_rect(new, place(display.rect, before))
                    display.validate()
                    if (
                        not contains(display.rect, bounds(new))
                        or not self.sole_window(new)
                        or self.app.isActive()
                        or attr(new, "AXDocument")
                        or blocked_dialog(new)
                    ):
                        raise Protected("文稿未进入扩展屏")
                    if self.app.isHidden() and X.AXUIElementSetAttributeValue(self.root, "AXHidden", False):
                        raise Protected("无法在扩展屏显示文稿")
                    for _ in range(20):
                        await asyncio.sleep(0.05)
                        display.validate()
                        if self.app.isActive() or not self.sole_window(new) or attr(new, "AXDocument"):
                            raise Protected("新文稿归属变化")
                        try:
                            current = identify(self.window.pid, bounds(new))
                        except Protected:
                            continue
                        if current.number == self.window.number or not contains(display.rect, current.bounds):
                            raise Protected("文稿窗口不唯一或位置异常")
                        self.win, self.window, self.original = new, current, before
                        self.verify(display)
                        return hidden
                    raise Protected("无法核对新文稿")
            await asyncio.sleep(0.05)
        if (
            self.app.isHidden()
            and self.is_gallery()
            and same_rect(bounds(self.win), self.window.bounds)
            and not self.app.isActive()
        ):
            if X.AXUIElementSetAttributeValue(self.root, "AXHidden", False):
                raise Protected("无法恢复模板库")
            await asyncio.sleep(0.45)
        if not self.is_gallery():
            raise Protected("模板库发生变化")
        self.verify(display)
        return None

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
            or blocked_dialog(self.win)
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


class PressPending(RuntimeError):
    """AppKit may invalidate the old window before returning the press receipt."""


class Unavailable(ValueError):
    """A validated point had no supported action. Nothing was sent."""


def pressable(hit, target, point):
    # Many AppKit controls expose an image or text label as the hit object.
    # Never search siblings, guess a nearby button or press the window itself.
    for depth in range(6):
        if hit is None or hit == target.win:
            break
        if X.AXUIElementGetPid(hit, None) != (0, target.window.pid) or attr(hit, "AXWindow") != target.win:
            raise Protected("控件归属发生变化")
        if attr(hit, "AXRole") in ("AXMenuItem", "AXMenuBarItem", "AXMenu", "AXLink", "AXSheet"):
            raise Protected("暂不支持这个控件")
        if attr(hit, "AXSubrole") in (
            "AXCloseButton",
            "AXMinimizeButton",
            "AXZoomButton",
            "AXFullScreenButton",
        ):
            raise Protected("禁止操作窗口控制按钮")
        if depth:
            rect = bounds(hit)
            if not rect or not contains(rect, (*point, 1, 1)):
                return None
        error, actions = X.AXUIElementCopyActionNames(hit, None)
        if not error and "AXPress" in (actions or ()):
            if attr(hit, "AXEnabled") is False:
                return None
            return hit
        hit = attr(hit, "AXParent")
    return None


class Input:
    def __init__(self):
        self.clip = ""
        self.point = None

    def dispatch(self, target, cmd, check, *, defer_press=False):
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
            button = pressable(hit, target, p)
            if button is None:
                raise Unavailable("点位没有可按下的控件")
            if defer_press:
                return button
            for _ in range(2 if cmd.verb == "double_click" else 1):
                check()
                error = X.AXUIElementPerformAction(button, "AXPress")
                if error:
                    # Do not dispatch twice. A disappearing element can report an
                    # error after PowerPoint has created its document window.
                    raise PressPending(error)
            return "press_control" if button == hit else "press_parent"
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
