"""Ephemeral, non-activating WebKit pane for the native PowerPoint regression."""

import asyncio
from contextlib import aclosing
import re
import time
from urllib.parse import urlsplit

import AppKit as A
import Quartz as Q
from helljumper.platforms.macos.capture import capture
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.types import ActionResult
from skydive_native.engine import Channel
from skydive_native.windows import Protected, contains

SITES = {
    "commons.wikimedia.org",
    "upload.wikimedia.org",
    "en.wikipedia.org",
    "zh.wikipedia.org",
    "unsplash.com",
    "images.unsplash.com",
    "www.pexels.com",
    "images.pexels.com",
    "pixabay.com",
}


def permitted(url):
    return bool(re.fullmatch(r"https://[a-zA-Z0-9./_%~#?=&+-]{1,400}", url) and urlsplit(url).netloc in SITES)


class Browser:
    def __init__(self, display, binary):
        self.binary = binary
        self.display = display
        self.process = self.number = None
        self.loaded = None

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(
            str(self.binary),
            str(self.display.id),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        self.number = int(await asyncio.wait_for(self.process.stdout.readline(), 5))
        async with asyncio.timeout(4):
            while True:
                if self.active() or self.process.returncode is not None:
                    raise Protected("浏览器启动中断")
                rows = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionIncludingWindow, self.number)
                if rows and rows[0].get("kCGWindowIsOnscreen"):
                    break
                await asyncio.sleep(0.05)
        self.verify()
        await asyncio.sleep(0.45)
        async with aclosing(capture(4, self.number, max_width=1280)) as frames:
            first = await asyncio.wait_for(anext(frames), 5)
            if first.pixels.size != (1280, 800):
                raise Protected("浏览器初始画面尺寸异常")
            return first

    def active(self):
        return (
            self.process
            and A.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier() == self.process.pid
        )

    def verify(self):
        if self.active() or self.process.returncode is not None:
            raise Protected("浏览器不在后台")
        rows = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionIncludingWindow, self.number)
        if not rows or len(rows) != 1:
            raise Protected("未找到浏览器窗口")
        win = rows[0]
        box = win["kCGWindowBounds"]
        if (
            win["kCGWindowOwnerPID"] != self.process.pid
            or win["kCGWindowNumber"] != self.number
            or not win["kCGWindowIsOnscreen"]
            or win["kCGWindowLayer"] != -1
            or not contains(self.display.rect, tuple(box[k] for k in ("X", "Y", "Width", "Height")))
        ):
            raise Protected("浏览器窗口已变更")

    async def navigate(self, url):
        self.verify()
        if not permitted(url):
            raise Protected("未授权网址")
        if self.loaded == url:
            return "unchanged"
        self.loaded = None
        self.process.stdin.write((url + "\n").encode())
        await self.process.stdin.drain()
        # One outstanding request. A timeout ends this channel, so a late
        # acknowledgement cannot be mistaken for a different navigation.
        try:
            status = await asyncio.wait_for(self.process.stdout.readline(), 10)
        except TimeoutError as exc:
            raise Protected("网页加载超时") from exc
        self.verify()
        if status == b"failed\n":
            return "failed"
        if status != b"loaded\n":
            raise Protected("网页状态不可用")
        self.loaded = url
        return "loaded"

    async def close(self):
        if self.process and self.process.returncode is None:
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 4)
            except TimeoutError:
                if self.process.returncode is None:
                    self.process.terminate()
                    await self.process.wait()


class TwoWindows(Channel):
    def __init__(self, display, target, browser, **kw):
        super().__init__(display, target, **kw)
        self.browser = browser
        self.web = False
        self.selected_ns = self.origin
        self.stale_callbacks = 0

    def select(self, web):
        self.web = web
        self.latest = None
        self.selected_ns = time.monotonic_ns()

    def policy(self):
        system, rules = super().policy()
        system += """\nYou can switch between two window streams with open_app Browser and open_app PowerPoint.
The browser has a visible address bar. Use open_url HTTPS_URL for public photographs from Wikimedia Commons,
Wikipedia, Unsplash, Pexels or Pixabay. Only URL navigation is available in the browser. The separate
browser has no access to the system clipboard. Verify every result on screen before continuing."""
        rules = rules.replace(
            "root ::= ", 'root ::= "open_app Browser" | "open_app PowerPoint" | address | ', 1
        )
        return system, rules + 'address ::= "open_url https://" [a-zA-Z0-9./_%~#?=&+-]+\n'

    def parse(self, line):
        if line in ("open_app Browser", "open_app PowerPoint"):
            return parse_action_line(line)
        if line.startswith("open_url "):
            if not permitted(line[9:]):
                raise Protected("网址不在素材来源范围内")
            return parse_action_line(line)
        return super().parse(line)

    def check(self):
        super().check()
        self.browser.verify()

    def publish(self, view):
        expected = self.browser.number if self.web else self.target.window.number
        if view.window != expected:
            return
        # Both live collectors have their own queues. A delayed callback
        # from before the switch must not enter the model's ordered stream.
        if view.callback_ns < self.selected_ns:
            self.stale_callbacks += 1
            return
        super().publish(view)

    async def web_stream(self):
        async with aclosing(capture(4, self.browser.number, max_width=1280, capture_fps=24)) as frames:
            async for view in frames:
                if self.web:
                    self.check()
                    if view.window != self.browser.number or view.pixels.size != (1280, 800):
                        raise Protected("浏览器画面来源变化")
                    self.publish(view)

    async def live(self):
        try:
            async with asyncio.TaskGroup() as group:
                other = group.create_task(self.web_stream())
                try:
                    await super().live()
                finally:
                    other.cancel()
        except Exception as exc:
            self.failure = exc
            self.safety_stop.set()
            self.tick.set()

    async def execute(self, cmd, frame):
        if cmd.verb not in ("open_app", "open_url"):
            if self.web and cmd.verb != "wait":
                return ActionResult(cmd, ok=False)
            return await super().execute(cmd, frame)
        self.current()
        status = None
        if cmd.verb == "open_url":
            self.select(True)
            status = await self.browser.navigate(cmd.args["text"])
        else:
            self.select(cmd.args["text"] == "Browser")
        self.last_post = time.monotonic_ns()
        self.latest = None
        after = await self.after(self.last_post + 250_000_000)
        self.log("view", browser=self.web, frame=after.frame, verb=cmd.verb, navigation=status)
        return ActionResult(cmd, ok=status not in ("failed", "unchanged"))
