"""Exclusive input/output for one private Mac. There is no host input backend."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from guest_guard import guarded
from guest_keys import guest_script
from helljumper.platforms.macos.capture import capture
from scenarios import INSPECT
from skydive_agent.types import ActionResult
from stream_decision.controls import KEYS
from .applications import Instance, inspect_instance, launch_code
from .editing import Edit, SourceMismatch


EDITOR = "com.apple.TextEdit"
BROWSER = "com.apple.Safari"
CALCULATOR = "com.apple.calculator"
APPS = {EDITOR: "TextEdit", BROWSER: "Safari", CALCULATOR: "Calculator"}
MAX_TEXT = 32_768
SIZE = (1280, 800)
ROOT = "/Users/admin/SkydiveDesk"
VERIFY = """
import subprocess, pathlib, sys
if (not subprocess.check_output(['sysctl','-n','hw.model']).startswith(b'VirtualMac')
        or subprocess.check_output(['sysctl','-n','kern.hv_vmm_present']).strip() != b'1'
        or str(pathlib.Path.home()) != '/Users/admin'):
    raise RuntimeError('Guest unavailable')
"""


def document(data):
    if not isinstance(data, str) or len(data) > (MAX_TEXT + 2) // 3 * 4:
        raise ValueError("文稿过大")
    raw = base64.b64decode(data, validate=True)
    if len(raw) > MAX_TEXT or b"\x00" in raw:
        raise ValueError("仅支持 32 KB 以内的 UTF-8 纯文本")
    raw.decode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def hidden_surface(pid, number):
    """Check the specific guest's layer, owner and size without scanning host windows."""
    import Quartz as q

    rows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionIncludingWindow, number)
    if not rows or len(rows) != 1:
        return False
    w = rows[0]
    box = w.get("kCGWindowBounds", {})
    return bool(
        w.get("kCGWindowIsOnscreen")
        and w.get("kCGWindowNumber") == number
        and w.get("kCGWindowOwnerPID") == pid
        and (box.get("Width"), box.get("Height")) == (1280, 800)
        and w.get("kCGWindowLayer", 0) < q.CGWindowLevelForKey(q.kCGDesktopWindowLevelKey)
    )


def pointer_guard(cmd):
    # The focused app can be frontmost even when the point hits another
    # app, a floating dialog or the wallpaper.
    if "x" not in cmd.args:
        return ""
    x, y = int(cmd.args["x"]), int(cmd.args["y"])
    return f"""
import Quartz as q
pid=front.processIdentifier()
if not AX.AXIsProcessTrusted(): sys.exit(77)
err,hit=AX.AXUIElementCopyElementAtPosition(AX.AXUIElementCreateSystemWide(),{x},{y},None)
if err==AX.kAXErrorNotImplemented:
    # Some apps don't expose accessible objects over their drawing canvas.
    # Test the actual mouse-down destination, including transparent panels.
    agent=AppKit.NSApplication.sharedApplication()
    agent.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
    if agent.activationPolicy()!=AppKit.NSApplicationActivationPolicyProhibited: sys.exit(77)
    screens=AppKit.NSScreen.screens()
    if len(screens)!=1 or tuple(screens[0].frame().size)!={SIZE!r}: sys.exit(77)
    target=AppKit.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(({x}+.5,{SIZE[1]}-{y}-.5),0)
    if not target or target<=0: sys.exit(77)
    windows=q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionIncludingWindow,target)
    if not windows or len(windows)!=1: sys.exit(77)
    w=windows[0]
    if (w.get('kCGWindowNumber')!=target or not w.get('kCGWindowIsOnscreen')
            or w.get('kCGWindowOwnerPID')!=pid or w.get('kCGWindowLayer')!=0): sys.exit(77)
elif err or hit is None:
    sys.exit(77)
else:
    err,owner=AX.AXUIElementGetPid(hit,None)
    if err or owner!=pid: sys.exit(77)
active=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if active is None or active.processIdentifier()!=pid or not active.isActive(): sys.exit(77)
"""


def action_code(cmd, bundle, allowed_page=None, file=None, *, instance=None):
    """Generate code for the clone only. Never pass model text as executable code."""
    if bundle not in APPS:
        if not isinstance(instance, Instance) or instance.bundle != bundle:
            raise ValueError("未选择应用")
        if cmd.verb not in ("click", "double_click", "scroll", "press", "hotkey"):
            raise ValueError("拖入的应用仅支持指针和导航操作")
        if cmd.verb in ("press", "hotkey"):
            chord = "+".join(cmd.args["keys"]).replace("command+", "cmd+")
            if chord not in KEYS and chord != "cmd+c":
                raise ValueError("未授权该组合键")
        action = guest_script(cmd, SIZE, native=True, target_size=SIZE)
        return VERIFY + instance.guarded(pointer_guard(cmd) + action)
    check = "if result.get('modal') is not False: sys.exit(77)\n"
    if cmd.verb == "open_url":
        url = cmd.args["text"]
        dest = urlsplit(url)
        if (
            bundle != BROWSER
            or not allowed_page
            or dest.scheme != "https"
            or url != allowed_page
            or dest.username is not None
            or dest.query
            or dest.fragment
            or not re.fullmatch(r"/[a-zA-Z0-9_./~-]*", dest.path)
        ):
            raise ValueError("未授权网址")
        action = f"subprocess.run(['open','-b',{BROWSER!r},{url!r}],check=True)"
    elif cmd.verb in {"type", "press", "hotkey", "scroll", "click", "double_click"}:
        action = guest_script(cmd, SIZE, native=True, target_size=SIZE)
        if cmd.verb == "type" and bundle != EDITOR:
            raise ValueError("仅可向工作区文稿输入文本")
        if bundle == EDITOR and cmd.verb in ("press", "hotkey", "type"):
            check += editor_guard(file)
        check += pointer_guard(cmd)
    else:
        raise ValueError("不支持该操作")
    return VERIFY + guarded(check + action, required_bundle=bundle)


def editor_guard(file):
    if not file:
        raise ValueError("没有可编辑的工作区文稿")
    return f"""
from urllib.parse import unquote,urlsplit
if (result.get("modal") is not False or result.get("role")!="AXTextArea"
        or unquote(urlsplit(result.get("document","")).path)!={file!r}
        or attr(focus,"AXEnabled")==False or attr(focus,"AXWindow")!=win
        or attr(focus,"AXValue") is None or attr(focus,"AXSelectedText") is None):
    sys.exit(77)
"""


class Device:
    def __init__(self, env, pid, window, log):
        self.env, self.pid, self.window, self.log = env, pid, window, log
        self.lock = asyncio.Lock()
        self.tick = asyncio.Event()
        self.safety_stop = asyncio.Event()
        self.weights = None
        self.latest = self.observer = self.app = self.file = self.site = None
        self.observation_error = None
        self.ready = False
        self.generation = self.request = 0
        self.selected = set()
        self.instances = {}
        self.last_post = 0

    def check(self, generation):
        if (
            generation != self.generation
            or self.safety_stop.is_set()
            or not hidden_surface(self.pid, self.window)
        ):
            raise RuntimeError("工作区已停止或显示身份已变化")

    async def call(self, code, generation):
        """Serialize guest requests. Cancellation drains an already posted operation."""
        async with self.lock:
            self.check(generation)
            pending = asyncio.create_task(asyncio.to_thread(self.env.controller.execute_python_command, code))
            try:
                result = await asyncio.shield(pending)
            except asyncio.CancelledError:
                await asyncio.gather(pending, return_exceptions=True)
                raise
            self.check(generation)
            return result["output"].strip()

    async def launch_dropped(self, bundle, generation):
        code = launch_code(bundle)
        self.app = None
        path = json.loads(await self.call(VERIFY + code, generation))
        if not path:
            raise ValueError("独立桌面未找到唯一的同款应用，未传输本机应用")
        for _ in range(20):
            result = await self.call(VERIFY + inspect_instance(), generation)
            instance = Instance.from_focus(bundle, path, result)
            if instance:
                await self.after(time.monotonic_ns() + 180_000_000)
                self.check(generation)
                self.instances[bundle] = instance
                self.selected.add(bundle)
                self.app = bundle
                return
            await asyncio.sleep(0.25)
        raise ValueError("应用未出现可操作的普通窗口，未授权输入")

    async def launch(self, bundle, data=None):
        if type(bundle) is not str or (data is not None and bundle != EDITOR):
            raise ValueError("此应用暂不支持")
        generation = self.generation
        if bundle not in APPS:
            return await self.launch_dropped(bundle, generation)
        file = self.file
        if data is not None:
            data = document(data)
            if file is not None:
                raise ValueError("已打开文稿，请先导出当前副本并开启新桌面")
        if bundle == EDITOR:
            if file is None:
                file = f"{ROOT}/Note-{secrets.token_hex(5)}.txt"
                content = data or ""
                script = f"""
import base64
folder=pathlib.Path({ROOT!r})
folder.mkdir(mode=0o700)
with pathlib.Path({file!r}).open("xb") as f:
    f.write(base64.b64decode({content!r},validate=True))
"""
            else:
                script = ""
            script += f"\nsubprocess.run(['open','-b',{EDITOR!r},{file!r}],check=True)"
        elif bundle == BROWSER and bundle not in self.selected:
            script = f"subprocess.run(['open','-b',{bundle!r},'about:blank'],check=True)"
        else:
            script = f"subprocess.run(['open','-b',{bundle!r}],check=True)"
        self.app = None
        await self.call(VERIFY + script, generation)
        self.file = file
        for _ in range(20):
            status = json.loads(await self.call(VERIFY + INSPECT, generation))
            if status.get("bundle") == bundle and status.get("modal") is False and "error" not in status:
                self.selected.add(bundle)
                self.app = bundle
                await self.after(time.monotonic_ns() + 180_000_000)
                return
            await asyncio.sleep(0.25)
        self.app = None
        raise RuntimeError("应用未就绪，请检查工作区画面")

    async def remove(self, bundle):
        if bundle not in self.selected:
            raise ValueError("应用没有加入桌面")
        self.selected.remove(bundle)
        instance = self.instances.pop(bundle, None)
        if self.app == bundle:
            self.app = None
        if bundle not in APPS and not instance:
            raise RuntimeError("应用身份已变化")
        await self.call(
            VERIFY
            + f"""
import AppKit, ApplicationServices as AX, time
for item in AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_({bundle!r}):
    if not ({instance.hide_check() if instance else "True"}): continue
    app = AX.AXUIElementCreateApplication(item.processIdentifier())
    AX.AXUIElementSetAttributeValue(app, 'AXHidden', True)
    for _ in range(20):
        error, hidden = AX.AXUIElementCopyAttributeValue(app,'AXHidden',None)
        if error == 0 and hidden: break
        time.sleep(.05)
    else: raise RuntimeError('Cannot hide')
""",
            self.generation,
        )

    async def export(self):
        """Return only the saved text of the document this workspace created."""
        if self.file is None:
            raise ValueError("没有工作区文稿")
        raw = await self.call(
            VERIFY
            + f"""
import base64, os, stat
p=pathlib.Path({self.file!r})
if p.parent.resolve() != pathlib.Path({ROOT!r}): raise RuntimeError("Unexpected location")
with os.fdopen(os.open(p, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK), 'rb') as f:
    s=os.fstat(f.fileno())
    if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_size>{MAX_TEXT}:
        raise RuntimeError("Unexpected document")
    print("DATA "+base64.b64encode(f.read({MAX_TEXT + 1})).decode())
""",
            self.generation,
        )
        if raw != "DATA" and not raw.startswith("DATA "):
            raise RuntimeError("未取得文稿")
        return document(raw[4:].strip())

    async def saved(self, generation):
        """Compare the current editor and its own saved copy in the guest, return only a flag."""
        if self.app != EDITOR or not self.file:
            return None
        code = (
            VERIFY
            + INSPECT
            + f"""
import os,stat
from urllib.parse import unquote,urlsplit
answer = "unknown"
if (result.get("bundle")=={EDITOR!r} and result.get("modal") is False
        and result.get("role")=="AXTextArea"
        and unquote(urlsplit(result.get("document","")).path)=={self.file!r}):
    p=pathlib.Path({self.file!r})
    live=attr(focus,"AXValue")
    if live is not None and p.parent.resolve()==pathlib.Path({ROOT!r}):
        with os.fdopen(os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as f:
            s=os.fstat(f.fileno())
            if stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_size<={MAX_TEXT}:
                disk=f.read({MAX_TEXT + 1}).decode("utf-8-sig")
                answer="same" if disk.replace("\\r\\n","\\n")==str(live) else "different"
print(answer)
"""
        )
        result = (await self.call(code, generation)).splitlines()[-1]
        return {"same": True, "different": False}.get(result)

    async def matches(self, edit: Edit, generation):
        """An original-text precondition. Report a boolean, never the document."""
        if self.app != EDITOR or EDITOR not in self.selected:
            raise RuntimeError("没有可编辑的焦点文本区")
        code = guarded(editor_guard(self.file) + edit.guard(), required_bundle=EDITOR)
        end = (await self.call(VERIFY + code, generation)).splitlines()[-1:]
        if end == ["source-mismatch"]:
            return False
        if end != ["posted"]:
            raise RuntimeError("无法核实文稿")
        return True

    async def replace_focused(self, edit: Edit, generation):
        """Check the original in the same guest process as each pre-paste action."""
        from skydive_agent.actions.parser import parse_action_line

        scope, text, save = edit.scope, edit.text, edit.save
        if self.app != EDITOR or EDITOR not in self.selected:
            raise RuntimeError("没有可编辑的焦点文本区")
        prefix = editor_guard(self.file)
        if scope not in ("field", "selection"):
            raise ValueError("无效的编辑范围")
        commands = ["press cmd+a"] if scope == "field" else []
        commands.append("type " + json.dumps(text, ensure_ascii=False))
        if save:
            commands.append("press cmd+s")
        for command in commands:
            parsed = parse_action_line(command)
            if not parsed or (parsed.verb == "type" and parsed.args["text"] != text):
                raise ValueError("文稿字符无法无损传输")
            action = guest_script(parsed, SIZE, native=True, target_size=SIZE)
            check = (
                ""
                if scope != "field" or not command.startswith("type ")
                else """
value=attr(focus,"AXValue")
if value is None or (value and attr(focus,"AXSelectedText")!=value): sys.exit(77)
"""
            )
            if command == "press cmd+s":
                if scope == "field":
                    check += f"\nif attr(focus,'AXValue')!={text!r}: sys.exit(77)\n"
            else:
                check = edit.guard() + check
            self.current()
            result = await self.call(
                VERIFY + guarded(prefix + check + action, required_bundle=EDITOR), generation
            )
            if result.splitlines()[-1:] == ["source-mismatch"]:
                raise SourceMismatch
            if result.splitlines()[-1:] != ["posted"]:
                raise RuntimeError("无法核实焦点或全选结果")
            await self.after(time.monotonic_ns() + 150_000_000)
        self.last_post = time.monotonic_ns()
        self.log("input_returned", at=self.last_post)
        return await self.saved(generation)

    async def live(self):
        from contextlib import aclosing

        try:
            async with aclosing(
                capture(
                    4, self.window, workspace_pid=self.pid, max_width=1280, capture_fps=24, queue_capacity=6
                )
            ) as feed:
                async for view in feed:
                    if view.pixels.size != (1280, 800) or view.window != self.window:
                        raise RuntimeError("显示来源变化")
                    self.latest = view
                    self.ready = True
                    self.log(
                        "source", frame=view.frame, callback=view.callback_ns, gap=bool(view.discontinuity)
                    )
                    if self.observer:
                        try:
                            self.observer.feed(view)
                        except Exception as exc:
                            # An inference failure invalidates the task, not the
                            # surrounding desktop or its unsaved documents.
                            self.observer = None
                            self.observation_error = exc
                            self.log("observation_error")
                    self.tick.set()
        finally:
            self.ready = False
            self.safety_stop.set()
            self.tick.set()

    def current(self):
        if self.observation_error:
            raise RuntimeError("当前任务的视频读取失败") from self.observation_error
        if (
            not self.ready
            or not self.latest
            or self.safety_stop.is_set()
            or not 0 <= time.monotonic_ns() - self.latest.callback_ns < 1_500_000_000
            or not hidden_surface(self.pid, self.window)
        ):
            raise RuntimeError("工作区视频已停更")
        return self.latest

    async def after(self, t):
        async with asyncio.timeout(6):
            while self.latest is None or self.latest.callback_ns <= t:
                if self.safety_stop.is_set():
                    raise RuntimeError("工作区已停止")
                self.tick.clear()
                await self.tick.wait()
        return self.current()

    def frame(self, seq):
        return self.current()

    def command_code(self, cmd):
        return action_code(cmd, self.app, self.site, self.file, instance=self.instances.get(self.app))

    async def execute(self, cmd, frame):
        generation = self.generation
        if cmd.verb == "wait":
            await asyncio.sleep(min(2, cmd.args["ms"] / 1000))
            return ActionResult(cmd)
        if self.app not in self.selected or frame.window != self.window:
            raise RuntimeError("目标应用已移出")
        code = self.command_code(cmd)
        self.current()
        self.log(
            "dispatch",
            verb=cmd.verb,
            frame=frame.frame,
            **{k: cmd.args[k] for k in ("x", "y") if k in cmd.args},
        )
        result = await self.call(code, generation)
        if result.splitlines()[-1:] != ["posted"]:
            raise RuntimeError("前台变化或操作被保护器拒绝")
        self.last_post = time.monotonic_ns()
        self.log("input_returned", at=self.last_post)
        next_view = await self.after(self.last_post + 200_000_000)
        self.log("receipt", before=frame.frame, after=next_view.frame)
        return ActionResult(cmd)
