"""Opt-in, billable macOS probe. Only a new diagnostic window is streamed."""
import argparse
import asyncio
import io
import json
import os
import time
from contextlib import aclosing

import AppKit
from PIL import ImageChops

from helljumper.platforms.macos.capture import capture
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.config import load_config
from skydive_agent.llm.minicpm_observer import MiniCPMObserver
from skydive_agent.types import ScreenFrame


class ReadOnlyClient:
    def __init__(self):
        self.replies = []

    async def send_text(self, raw):
        event = json.loads(raw)
        if event["type"] == "say":
            self.replies.append(event["data"]["text"])
        if event["type"] == "computer.commands":
            for command in event["data"]["cmds"]:
                if command["mode"] != "dry-run":
                    raise RuntimeError("Diagnostic must not operate the desktop")
                done = command["line"].split()[0] == "done"
                await self.session.handle_json(json.dumps({
                    "type": "computer.command.results", "data": {"results": [{
                        "cmd_id": command["cmd_id"], "ok": done, "error": None if done else "read_only",
                    }]},
                }))


async def main(with_runtime):
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    screen = AppKit.NSScreen.mainScreen()
    display = int(screen.deviceDescription()["NSScreenNumber"])
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((120, 120), (640, 360)), AppKit.NSWindowStyleMaskTitled, AppKit.NSBackingStoreBuffered, False,
    )
    window.setReleasedWhenClosed_(False)
    window.setTitle_("MiniSkydive · isolated observer test")
    label = AppKit.NSTextField.labelWithString_("Loading…")
    label.setFrame_(((60, 110), (520, 120)))
    label.setAlignment_(AppKit.NSTextAlignmentCenter)
    label.setFont_(AppKit.NSFont.systemFontOfSize_(32))
    window.contentView().addSubview_(label)
    window.orderFrontRegardless()
    window.display()
    AppKit.NSRunLoop.currentRunLoop().runUntilDate_(AppKit.NSDate.dateWithTimeIntervalSinceNow_(0.25))
    if window.windowNumber() <= 0 or not window.isVisible():
        raise RuntimeError("Diagnostic window unavailable")
    start = time.monotonic()
    counts = {}

    def record(event, **fields):
        counts[event] = counts.get(event, 0) + 1
        print(json.dumps({"seconds": round(time.monotonic() - start, 3), "event": event, **fields}), flush=True)

    task = None
    if with_runtime:
        os.environ["SKYDIVE_CAPTURE_DISPLAY_ID"] = str(display)
        cfg = load_config("config.toml")
        if cfg.llm.model != "gpt-6.1-terra" or not cfg.llm.api_key() or cfg.llm.fallback_model:
            raise RuntimeError("Configure Terra with no fallback for the read-only diagnostic")
        cfg.context.persistent_desktop_memory = cfg.context.restore_recent_memory = False
        cfg.agent.minicpm_observer = cfg.agent.dry_run = True
        cfg.agent.proactive_screen_watch = cfg.agent.auto_capture_screen = False
        cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
        cfg.agent.batch_actions_max = 0
        cfg.agent.max_steps_per_task = 8
        cfg.agent.allow_slow_bash = False
        base = SkyDiveRuntime(cfg)
        client = ReadOnlyClient()
        session = client.session = SkydiveAppSession(client, base)
        await session.handle_json(json.dumps({"type": "session.create", "data": {
            "mode": "dry-run", "live": False, "displays": [{"id": display}],
        }}))
        record("native_session", session=session.session_id)
    else:
        observer = MiniCPMObserver(display, asyncio.Event().set, record)
        observer.start()
    try:
        async with aclosing(capture(4, window=window.windowNumber(), max_width=640, capture_fps=8)) as stream:
            previous = None
            last_pixels = None
            async for frame in stream:
                elapsed = time.monotonic() - start
                if with_runtime and task and task.done():
                    break
                if not with_runtime and (observer.status == "failed" or elapsed >= 17):
                    break
                scene = 0 if elapsed < 5 else 1 if elapsed < 12 else 2
                if scene != previous:
                    record("scene", scene=scene)
                    label.setStringValue_(["Loading…", "Error: Retrying…", "Document ready: AZURE"][scene])
                    label.setTextColor_([AppKit.NSColor.labelColor(), AppKit.NSColor.systemRedColor(),
                                         AppKit.NSColor.systemGreenColor()][scene])
                    window.display()
                    previous = scene
                if frame.discontinuity:
                    record("capture_gap")
                if frame.frame % 2 == 0:
                    pixels = frame.pixels.convert("L").resize((160, 90))
                    change = 1.0
                    if last_pixels is not None:
                        diff = ImageChops.difference(last_pixels, pixels)
                        change = sum(diff.histogram()[20:]) / (160 * 90)
                    last_pixels = pixels
                    buffer = io.BytesIO()
                    frame.pixels.save(buffer, format="JPEG")
                    if with_runtime:
                        await session.handle_binary(MEDIA_HEADER.pack(1, elapsed, frame.frame) + buffer.getvalue())
                        await session.handle_json(json.dumps({"type": "media.frame.meta", "data": {
                            "seq": frame.frame, "display": display, "change_ratio": change,
                        }}))
                        if not task:
                            task = asyncio.create_task(session._start_task(
                                "仅观察此测试窗口，不要操作电脑。等待画面出现 Document ready 后，告诉我其后的英文单词。若还在加载或重试，请等待。",
                                source="text", wait=True,
                            ))
                        continue
                    observer.feed(ScreenFrame(buffer.getvalue(), *frame.pixels.size, seq=frame.frame), display, change)
                if not with_runtime:
                    observer.take(interrupt_after=start)
                    observer.take()
    finally:
        if with_runtime:
            await session.runtime.aclose()
            await base.aclose()
        else:
            await observer.close()
        window.close()
    if with_runtime:
        result = await task
        record("runtime_result", status=result["status"], observer=result["video_observer"])
        if result["status"] != "completed" or not any("AZURE" in text for text in client.replies):
            raise RuntimeError("The task model did not return the visible test word")
        counts = result["video_observer"]["counts"]
    if counts.get("failed") or counts.get("committed", 0) < 5:
        raise RuntimeError("Live stream not confirmed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-runtime", action="store_true")
    asyncio.run(asyncio.wait_for(main(parser.parse_args().with_runtime), timeout=45))
