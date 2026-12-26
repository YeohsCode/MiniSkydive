"""Compare two batch boundaries on the same live guest callbacks. Never send a model action."""

import argparse
import asyncio
import json
import os
import secrets
import time
from contextlib import AsyncExitStack, aclosing

from helljumper.contracts import SessionConfig, UserCommand
from helljumper.platforms.macos.capture import capture
from helljumper.platforms.macos.desktop import window_by_id
from helljumper.streaming.backend import Backend
from helljumper.streaming.live import live_samples
from helljumper.streaming.scheduler import ChunkScheduler
from machine import guest
from scenarios import disturb, inspect, prepare
from storage import sha, verify
from transfer import WORDS
from window_probe import ANCHOR, HERE, OBSERVER, ROOT, WindowVideo, visible


async def compare(env, pid, number, log):
    if window_by_id(number).pid != pid:
        raise RuntimeError("Wrong guest")
    token = " ".join(secrets.SystemRandom().sample(WORDS, 2))
    await prepare(env, dict(app="TextEdit", text=token))
    video = WindowVideo(number, log, observe=True)
    stats = {}
    queues = [asyncio.Queue(16), asyncio.Queue(16)]
    enough = asyncio.Event()
    model = Backend(OBSERVER, bits=4, compact=True, bridge_ms=1500)

    async def broadcast():
        async with aclosing(capture(4, number, max_width=1280, stats=stats)) as source:
            async for frame in source:
                if frame.window != number or frame.pixels.size != (1280, 800):
                    raise RuntimeError("Changed source")
                for q in queues:
                    q.put_nowait(frame)
        raise RuntimeError("Capture ended")

    async def frames(q):
        while True:
            yield await q.get()

    async def schedule(media):
        clock = ChunkScheduler(4, 500)
        source = frames(queues[int(media)])
        async with aclosing(live_samples(source, lambda: clock, require_boundary=media)) as samples:
            async for frame, selected, chunks in samples:
                if media and selected:
                    video.push(frame)
                for chunk in chunks:
                    log("media" if media else "timer", start=chunk.start_ms, end=chunk.end_ms,
                        samples=[f.frame for f in chunk.frames], pts=[f.pts_ms for f in chunk.frames],
                        closed_by=frame.pts_ms if frame else None, gap=chunk.reset, complete=chunk.complete)
                    if media:
                        await model.append(chunk)

    async def observe():
        async for event in model.events():
            video.observe(event)
            m = event.metrics
            log("observation", commit=m["commit"], frame=event.frame, samples=m["frames"],
                valid=m["complete"], dropped=m.get("dropped", 0), reset=m.get("reset"),
                delay_ms=m.get("callback_to_commit_ms"))
            if m["commit"] >= 36:
                enough.set()
        raise RuntimeError("Observer stopped")

    async with AsyncExitStack() as cleanup, asyncio.TaskGroup() as group:
        await model.start(SessionConfig("boundaries", capacity=2))
        cleanup.push_async_callback(model.close)
        await model.instruct(UserCommand(1, ANCHOR))
        cleanup.push_async_callback(model.cancel, 1)
        workers = [group.create_task(coro) for coro in (broadcast(), schedule(False), schedule(True), observe())]
        try:
            async with asyncio.timeout(55):
                start = await visible(video, token)
                if (await inspect(env))["app"] != "TextEdit":
                    raise RuntimeError("Editor unavailable")
                log("editor", frame=start.frame)
                await asyncio.sleep(3)
                await disturb(env, "focus")
                await asyncio.sleep(3)
                if (await inspect(env))["app"] != "Calculator":
                    raise RuntimeError("Switch not confirmed")
                log("switch", frame=video.current().frame)
                await disturb(env, "dialog")
                alert = await visible(video, "Break reminder")
                if (await inspect(env))["app"] != "osascript":
                    raise RuntimeError("Dialog not confirmed")
                log("dialog", frame=alert.frame)
                await enough.wait()
        finally:
            for worker in workers:
                worker.cancel()
    log("capture", **stats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    args = parser.parse_args()
    if not args.label.isalnum():
        parser.error("Use an alphanumeric label")
    verify()
    os.umask(0o077)
    dest = ROOT / args.label
    dest.mkdir(exist_ok=False)
    with (dest / "events.jsonl").open("x", buffering=1) as out:
        def log(event, **kwargs):
            out.write(json.dumps(dict(event=event, ns=time.monotonic_ns(), **kwargs)) + "\n")
            if event not in {"observation", "media", "timer"}:
                print(event, kwargs, flush=True)

        log("plan", manifest=sha(HERE / "frozen.sha256"), model=OBSERVER, fps=4, chunk_ms=500)
        with guest(dest) as parts:
            asyncio.run(compare(*parts, log))


if __name__ == "__main__":
    main()
