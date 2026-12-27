"""One opt-in real PowerPoint attempt. No global events or API edits."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import time
import tempfile
import subprocess
import threading
import objc
import zipfile
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

import AppKit as A
import ApplicationServices as X
import Quartz as Q
from helljumper.platforms.macos.desktop import attr, bounds
from scenarios import ocr
from skydive_native.display import Display, screens
from skydive_native.engine import Channel
from skydive_native.windows import PPT, Target, set_rect, place, contains, blocked_dialog
from skydive_native.session import explanation
from stream_decision.isolation import Witness
from stream_decision.native_browser import Browser, TwoWindows


class Stop(Exception):
    pass


def ensure(test, message):
    if not test:
        raise Stop(message)


def instances():
    return A.NSRunningApplication.runningApplicationsWithBundleIdentifier_(PPT)


def check_empty(path):
    # No package writes. Only accept an existing disposable zero-slide copy.
    folder = Path(__file__).resolve().parents[2] / "runs"
    ensure(
        path.resolve().is_relative_to(folder)
        and path.suffix.lower() == ".pptx"
        and not path.is_symlink()
        and path.is_file()
        and path.stat().st_nlink == 1,
        "use an existing standalone test fixture under runs",
    )
    ensure(
        hashlib.sha256(path.read_bytes()).hexdigest()
        == "e10cc9e120961f6bd4074a373c9c80d2a06c497157e8f4972977b7bea83a8f34",
        "not a known zero-slide fixture",
    )


def belongs(document, path):
    url = urlparse(str(attr(document, "AXDocument") or ""))
    return (
        url.scheme == "file"
        and url.netloc in ("", "localhost")
        and Path(unquote(url.path)) == path
        and not path.is_symlink()
    )


def observe(document, started):
    """Read only a file this new document just saved. Never change the score based on a receipt."""
    uri = attr(document, "AXDocument") or ""
    url = urlparse(str(uri))
    if url.scheme != "file" or url.netloc not in ("", "localhost"):
        return None
    path = Path(unquote(url.path))
    if (
        path.suffix.lower() != ".pptx"
        or not path.is_file()
        or path.is_symlink()
        or path.stat().st_birthtime < started
    ):
        return None
    with zipfile.ZipFile(path) as z:
        pages = [p for p in z.namelist() if p.startswith("ppt/slides/slide") and p.endswith(".xml")]
        tree = [ET.fromstring(z.read(p)) for p in pages]
        return dict(
            slides=len(pages),
            editable=[len(t.findall(".//{*}t")) for t in tree],
            pictures=[len(t.findall(".//{*}pic")) for t in tree],
        )


def original():
    file = Path(__file__).resolve().parents[1] / "macarena/observer_eval/revisions/SLIDES.md"
    (goal,) = [s[2:] for s in file.read_text().splitlines() if s.startswith("> ")]
    return goal


class Trial:
    def __init__(self):
        self.start = time.monotonic()
        self.submitted = None
        self.app = self.win = self.root = self.task = None
        self.screen = Display()
        self.focus = False
        self.gallery = False
        self.browser = None
        self.witness = Witness()
        self.events = []
        self.host = None

    def log(self, event, **kw):
        if event == "proposal":
            cmd = kw.get("action", "")
            kw = dict(step=kw["step"], verb=cmd.split(" ", 1)[0] if cmd else None)
        elif event not in {
            "attempt",
            "posted",
            "engine",
            "decision",
            "feedback",
            "veto",
            "verified",
            "stop",
            "begin",
            "end",
            "prepared",
            "cleanup",
            "rejected",
            "pending",
            "handoff",
            "view",
            "browser",
        }:
            return
        now = time.monotonic()
        row = dict(event=event, wall=round(now - self.start, 3), **kw)
        if self.submitted:
            row["elapsed"] = round(now - self.submitted, 3)
        self.events.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    def focus_check(self):
        if (
            self.focus
            or (self.browser and self.browser.active())
            or str(A.NSWorkspace.sharedWorkspace().frontmostApplication().bundleIdentifier()) == PPT
        ):
            self.focus = True
            raise Stop("Test app took focus")

    def monitor_windows(self, quit_event):
        # Independent of AX calls blocking the main loop. No titles or images.
        samples = outside = 0
        first = last = None
        while not quit_event.wait(0.015):
            if not self.app:
                continue
            with objc.autorelease_pool():
                pids = {self.app.processIdentifier()}
                if self.browser and self.browser.process:
                    pids.add(self.browser.process.pid)
                rows = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly, 0)
                if rows is None:
                    raise Stop("window list unavailable")
                samples += 1
                for row in rows:
                    if row["kCGWindowOwnerPID"] not in pids:
                        continue
                    rect = row["kCGWindowBounds"]
                    x, y, w, h = (rect[k] for k in ("X", "Y", "Width", "Height"))
                    if (
                        w > 0
                        and h > 0
                        and row["kCGWindowAlpha"] > 0
                        and any(
                            x < a + c and y < b + d and x + w > a and y + h > b
                            for a, b, c, d in self.screen.base.values()
                        )
                    ):
                        outside += 1
                        last = round(time.monotonic() - self.start, 3)
                        if first is None:
                            first = dict(
                                wall=last,
                                app="ppt"
                                if row["kCGWindowOwnerPID"] == self.app.processIdentifier()
                                else "browser",
                                size=[w, h],
                                layer=row["kCGWindowLayer"],
                            )
                        break
        return dict(samples=samples, on_original_display=outside, first=first, last=last)

    async def watch(self):
        while True:
            A.NSRunLoop.currentRunLoop().runUntilDate_(A.NSDate.dateWithTimeIntervalSinceNow_(0.001))
            self.witness.check()
            if self.host:
                self.host.check()
            try:
                self.focus_check()
            except Stop:
                self.task.cancel()
                return
            await asyncio.sleep(0.015)

    async def prepare(self, empty=None):
        ensure(not instances(), "PowerPoint already running")
        ensure(X.AXIsProcessTrusted() and Q.CGPreflightScreenCaptureAccess(), "permissions unavailable")
        await self.screen.start()
        ensure(not instances(), "PowerPoint opened elsewhere")
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/open",
            "-g",
            "-j",
            "-a",
            "/Applications/Microsoft PowerPoint.app",
            *([str(empty)] if empty else []),
        )
        ensure(await proc.wait() == 0, "launch failed")
        async with asyncio.timeout(25):
            while not instances():
                await asyncio.sleep(0.1)
            (self.app,) = instances()
            self.root = X.AXUIElementCreateApplication(self.app.processIdentifier())
            while not attr(self.root, "AXWindows"):
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.8)
        self.focus_check()
        ensure(self.app.isHidden(), "PowerPoint did not stay hidden on launch")
        (self.win,) = attr(self.root, "AXWindows")
        if empty:
            ensure(
                belongs(self.win, empty) and not blocked_dialog(self.win),
                "unexpected document",
            )
            set_rect(self.win, place(self.screen.rect, bounds(self.win)))
            await asyncio.sleep(0.4)
            self.focus_check()
            ensure(
                self.app.isHidden()
                and contains(self.screen.rect, bounds(self.win))
                and belongs(self.win, empty),
                "position not confirmed",
            )
            ensure(
                not X.AXUIElementSetAttributeValue(self.root, "AXHidden", False), "could not show document"
            )
            await asyncio.sleep(0.6)
            target = await Target.join(PPT, self.screen)
            ensure(
                target.win == self.win and belongs(target.win, empty) and target.sole_window(self.win),
                "window mismatch",
            )
            return target
        ensure(
            not attr(self.win, "AXDocument") and not attr(self.win, "AXModal"), "unexpected launch document"
        )
        tabs = [
            t
            for c in attr(self.win, "AXChildren") or ()
            if attr(c, "AXRole") == "AXTabGroup"
            for t in attr(c, "AXChildren") or ()
            if attr(t, "AXTitle") in ("New", "新建")
        ]
        ensure(len(tabs) == 1, "no template gallery")
        self.gallery = True
        rect = place(self.screen.rect, (0, 0, 1280, 800))
        set_rect(self.win, rect)
        await asyncio.sleep(0.35)
        ensure(bounds(self.win) == rect, "window placement failed")
        ensure(not X.AXUIElementPerformAction(tabs[0], "AXPress"), "New tab unavailable")
        await asyncio.sleep(0.4)
        self.focus_check()
        ensure(attr(tabs[0], "AXValue") and self.app.isHidden(), "template tab not selected")
        ensure(
            not X.AXUIElementSetAttributeValue(self.root, "AXHidden", False),
            "cannot reveal background window",
        )
        await asyncio.sleep(0.7)
        self.focus_check()
        return await Target.join(PPT, self.screen, allow_startup=True)

    async def run(self, args):
        original_screens = screens()
        self.task = asyncio.current_task()
        monitor = asyncio.create_task(self.watch())
        quit_event = threading.Event()
        windows = asyncio.create_task(asyncio.to_thread(self.monitor_windows, quit_event))
        source = c = None
        try:
            if args.empty:
                check_empty(args.empty)
            target = await self.prepare(args.empty)
            if args.browser:
                self.browser = Browser(self.screen, args.binary)
                blank = await self.browser.start()
                self.focus_check()
                ensure("blank" in " ".join(await asyncio.to_thread(ocr, blank)).lower(), "browser failed")
                self.log("browser", blank=True, background=True)
                c = TwoWindows(self.screen, target, self.browser, log=self.log)
            else:
                c = Channel(self.screen, target, log=self.log)
            source = asyncio.create_task(c.live())
            first = await c.after(time.monotonic_ns() + 400_000_000)
            words = " ".join(await asyncio.to_thread(ocr, first)).lower()
            ensure(
                (
                    ("click to add first slide" in words or "单击添加第一张幻灯片" in words)
                    and observe(target.win, 0)["slides"] == 0
                )
                if args.empty
                else ("blank" in words and "presentation" in words) or "空白演示" in words,
                "PowerPoint initial frame unverified",
            )
            self.focus_check()
            self.log(
                "prepared",
                background=True,
                zero_slide=bool(args.empty),
                window_size=list(first.pixels.size),
                host=self.witness.report(),
            )
            goal = original()
            start = time.time()
            self.host = Witness()
            self.submitted = time.monotonic()
            self.log("begin", goal_sha256=hashlib.sha256(goal.encode()).hexdigest())
            try:
                status = await c.run(goal, args)
            except Exception as exc:
                status = explanation(exc)
            self.log("end", status=status)
            self.focus_check()
            if not c.safety_stop.is_set():
                if self.browser and c.web:
                    c.select(False)
                last = await c.after(time.monotonic_ns() + 350_000_000)
                words = " ".join(await asyncio.to_thread(ocr, last)).lower()
                if args.empty:
                    ensure(belongs(target.win, args.empty), "document changed")
                self.log(
                    "verified",
                    stale_callbacks=getattr(c, "stale_callbacks", 0),
                    shows_zero="click to add first slide" in words,
                    shows_three="slide 3 of 3" in words,
                    frame=last.frame,
                    still_gallery="blank presentation" in words,
                    frame_changed=last.pixels != first.pixels,
                    slide_one="slide 1 of 1" in words,
                    empty_title="click to add title" in words,
                    empty_subtitle="click to add subtitle" in words,
                    file=observe(target.win, 0 if args.empty else start),
                    written_since_submit=args.empty.stat().st_mtime >= start if args.empty else None,
                )
            else:
                self.log("rejected", reason="bound window unavailable")
        except (Exception, asyncio.CancelledError) as e:
            self.log(
                "stop", reason="focus" if self.focus else (str(e) if isinstance(e, Stop) else explanation(e))
            )
        finally:
            if source:
                source.cancel()
                await asyncio.gather(source, return_exceptions=True)
            if self.browser:
                await self.browser.close()
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            if (
                args.empty
                and c
                and not self.focus
                and not self.app.isActive()
                and belongs(self.win, args.empty)
                and c.target.sole_window(self.win)
                and not blocked_dialog(self.win)
            ):
                # Avoid eliciting save dialogs. Never save after the task.
                if (
                    self.events
                    and self.events[-1].get("shows_zero")
                    and not self.events[-1].get("frame_changed")
                ):
                    self.app.terminate()
                    await asyncio.sleep(0.65)
                else:
                    X.AXUIElementSetAttributeValue(self.root, "AXHidden", True)
            # Only dismiss the exact, unedited startup gallery opened above.
            if (
                self.gallery
                and self.app
                and self.win
                and not self.app.isActive()
                and not self.app.isTerminated()
                and list(attr(self.root, "AXWindows") or []) == [self.win]
                and not attr(self.win, "AXDocument")
                and not attr(self.win, "AXEdited")
                and any(attr(child, "AXRole") == "AXTabGroup" for child in attr(self.win, "AXChildren") or [])
                and any(
                    attr(t, "AXTitle") in ("Recent", "最近")
                    for child in attr(self.win, "AXChildren") or []
                    for t in attr(child, "AXChildren") or []
                )
            ):
                self.app.terminate()
                await asyncio.sleep(0.65)
            elif (
                c
                and c.target.win != self.win
                and not self.app.isActive()
                and not attr(c.target.win, "AXDocument")
                and not attr(c.target.win, "AXEdited")
                and c.target.sole_window(c.target.win)
                and self.events
                and self.events[-1].get("slide_one")
                and self.events[-1].get("empty_title")
                and self.events[-1].get("empty_subtitle")
            ):
                self.app.terminate()
                await asyncio.sleep(0.7)
            quit_event.set()
            self.screen.close()
            window_counts = await windows
            await asyncio.sleep(0.6)
            self.log(
                "cleanup",
                windows=window_counts,
                focus=self.focus,
                submitted=self.submitted is not None,
                restored=screens() == original_screens,
                host=self.witness.report(),
                task_host=self.host.report() if self.host else None,
                still_open=bool(instances()),
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--allow-test-start", action="store_true", required=True)
    parser.add_argument(
        "--empty", type=Path, help="Open an existing disposable zero-slide fixture under runs"
    )
    args = parser.parse_args()
    if args.empty:
        args.empty = args.empty.absolute()
    assert (args.model_dir / "Qwen3.6-35B-A3B-Q4_K_M.gguf").is_file()
    with tempfile.TemporaryDirectory(prefix="skydive-ppt-") as build:
        if args.browser:
            args.binary = Path(build) / "browser"
            subprocess.run(
                ["/usr/bin/swiftc", Path(__file__).with_name("WebWindow.swift"), "-o", args.binary],
                check=True,
            )
        asyncio.run(Trial().run(args))
