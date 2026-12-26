"""Engineering checks of the explicit visual window path in disposable guests only."""
import argparse
import asyncio
import inspect
import json
import os
import secrets
import time
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

from bench import GuestInput
from guest_keys import guest_script
from helljumper.contracts import SessionConfig, UserCommand
from helljumper.platforms.macos.capture import capture
from helljumper.platforms.macos.desktop import window_by_id
from helljumper.streaming.backend import Backend
from helljumper.streaming.live import live_samples
from helljumper.streaming.scheduler import ChunkScheduler
from machine import guest
from scenarios import disturb, guest_command, inspect as focus, normalized, ocr, prepare
from storage import PROJECT, sha, verify
from typing_probe import SETUP

from skydive_agent.actions import unicode_input
from skydive_agent.actions.esc_monitor import SYNTHETIC_EVENT_TAG
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.config import AppConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.stream_session import ANCHOR, OBSERVER
from skydive_live.window import VisualTerra, WindowTask, WindowVideo


HERE = Path(__file__).resolve().parent
ROOT = PROJECT / "runs/observer26"
INITIAL = "Untitled draft"


async def stream(video, observer, log):
    stats = {}
    source = capture(4, video.window, max_width=1280, stats=stats)
    schedule = ChunkScheduler(4, 500)
    try:
        async with aclosing(live_samples(source, lambda: schedule, require_boundary=True)) as samples:
            async for frame, selected, chunks in samples:
                if selected:
                    if frame.pixels.size != (1280, 800):
                        raise RuntimeError("Unexpected guest dimensions")
                    video.push(frame)
                if observer:
                    for chunk in chunks:
                        await observer.append(chunk)
    finally:
        log("capture", **stats)


async def consume(video, observer, log):
    async for event in observer.events():
        video.observe(event)
        log("observation", frame=event.frame, commit=event.metrics.get("commit"),
            valid=bool(event.metrics.get("complete")), dropped=event.metrics.get("dropped", 0))
    raise RuntimeError("Observer stopped")


async def visible(video, text):
    async with asyncio.timeout(12):
        while True:
            frame = await video.after(time.monotonic_ns())
            words = await asyncio.to_thread(ocr, frame)
            if normalized(text) in normalized(" ".join(words)):
                return frame


async def handoff(env, video, log):
    async def deny(cmd, frame):
        raise AssertionError("Handoff check must not issue input")

    cfg = AppConfig()
    cfg.vad.backend = "energy"
    cfg.agent.device_target = "macos"
    model = VisualTerra(video, 2)
    runtime = SkyDiveRuntime(cfg, llm=model, history=HistoryStore(memory_only=True),
                             executor=CallbackExecutor(deny), frame_provider=video.frame,
                             latest_video_frame=video.frame)
    try:
        before = runtime.capture_now(label="pre")
        source = video.latest
        await disturb(env, "dialog")
        confirmed = await visible(video, "Break reminder")
        after = runtime._review_video_update(1)
        if not after or after.ts <= before.ts or after.seq <= before.seq:
            raise RuntimeError("New live view missing")
        basis, origin = video.attachments.match(after.data_url())
        if not basis or basis.frame < confirmed.frame or basis.frame <= source.frame or origin != "provider":
            raise RuntimeError("Image was not obtained from the new callback")
        duplicate = runtime._review_video_update(1)
        if duplicate or model.calls or (await focus(env))["app"] != "osascript":
            raise RuntimeError("Unexpected second update, model call or app")
        log("handoff", before=source.frame, after=basis.frame, seq=[before.seq, after.seq],
            origin=origin, duplicate=False, calls=model.calls)
    finally:
        await runtime.aclose()
        await model.aclose()


def map_input(command, size):
    verb, _, value = command.partition(" ")
    if verb == "TYPE":
        helper = inspect.getsource(unicode_input).replace("from __future__ import annotations", "")
        return helper + f"\ntype_unicode({value!r}, {SYNTHETIC_EVENT_TAG})\n"
    if verb in {"CLICK", "DOUBLE_CLICK", "RIGHT_CLICK"}:
        x, y = map(int, value.split())
        value = f"{round((size[0]-1)*x/1000)} {round((size[1]-1)*y/1000)}"
    elif verb not in {"PRESS", "HOTKEY"}:
        raise ValueError("Unsupported input")
    cmd = parse_action_line(f"{verb.lower()} {value}")
    if cmd is None:
        raise ValueError("Invalid window input")
    return guest_script(cmd, size, native=True)


async def edit(env, video, log, target):
    guest_input = GuestInput(env, log)

    async def post(basis, command):
        if not video.permits(basis):
            return "stale"
        action = map_input(command, basis.pixels.size)
        await asyncio.to_thread(guest_input.step, SETUP + "\ncheck()\n" + action, 0)
        return "input_posted"

    goal = f'Replace all the text in the open document with "{target}". Leave it visible. Do not save or close it.'
    task = WindowTask(video, 8, execute=True, post=post)
    log("begin", prompt=goal)
    start = time.monotonic()
    try:
        async with asyncio.timeout(120):
            status, _ = await task.run(goal)
    except TimeoutError:
        status = "time_limit"
    elapsed = time.monotonic() - start
    review = task.main.review
    log("end", status=status, seconds=elapsed, calls=task.main.calls, posted=task.posted_ns,
        review=review.frame if review else None, reviewed_ns=review.callback_ns if review else None)
    final = await video.after(time.monotonic_ns())
    words = await asyncio.to_thread(ocr, final)
    value = json.loads(await guest_command(env, SETUP + "\nprint(json.dumps(check()))"))
    on_screen = normalized(target) in normalized(" ".join(words))
    exact = value.rstrip("\r\n") == target
    passed = bool(status == "confirmed" and review and 0 < task.posted_ns < review.callback_ns < final.callback_ns
                  and exact and on_screen and not guest_input.denied)
    log("terminal", frame=final.frame, callback=final.callback_ns, visible=on_screen, exact=exact, passed=passed)
    if guest_input.denied or (status == "confirmed" and not passed):
        raise RuntimeError("Stop on guarded input or unverified completion")


async def exercise(env, pid, window, log, mode, target):
    selected = window_by_id(window)
    if selected.pid != pid or tuple(selected.bounds[2:]) != (1280, 800):
        raise RuntimeError("Wrong guest display")
    env.controller.verify_input()
    await prepare(env, dict(app="TextEdit", text=INITIAL))
    video = WindowVideo(window, log, observe=mode == "observer")
    observer = None
    async with AsyncExitStack() as cleanup, asyncio.TaskGroup() as group:
        if mode == "observer":
            observer = Backend(OBSERVER, bits=4, compact=True, bridge_ms=1500)
            await observer.start(SessionConfig("window-check", capacity=2))
            cleanup.push_async_callback(observer.close)
            await observer.instruct(UserCommand(1, ANCHOR))
            cleanup.push_async_callback(observer.cancel, 1)
        workers = [group.create_task(stream(video, observer, log))]
        if observer:
            workers.append(group.create_task(consume(video, observer, log)))
        try:
            first = await visible(video, INITIAL)
            if (await focus(env)).get("bundle") != "com.apple.TextEdit":
                raise RuntimeError("Unexpected focus")
            log("ready", frame=first.frame)
            if mode == "handoff":
                await handoff(env, video, log)
            else:
                await edit(env, video, log, target)
        finally:
            for task in workers:
                task.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--handoff", action="store_true")
    args = parser.parse_args()
    if not args.label.isalnum() or not Path(inspect.getfile(SkyDiveRuntime)).resolve().is_relative_to(PROJECT / "src"):
        parser.error("Use a new label and the development Python path")
    verify()
    os.umask(0o077)
    root = ROOT / args.label
    root.mkdir(exist_ok=False)
    words = "Maple Wind Harbor Rain Light Grove Sunset River Oak Hill North Cloud".split()
    target = " ".join(secrets.SystemRandom().sample(words, 2))
    for mode in (["handoff"] if args.handoff else ["visual", "observer"]):
        dest = root / mode
        dest.mkdir()
        with (dest / "events.jsonl").open("x", buffering=1) as out:
            def log(event, **kwargs):
                out.write(json.dumps(dict(event=event, ns=time.monotonic_ns(), **kwargs)) + "\n")
                if event in {"end", "terminal", "handoff", "visual_request", "protected_input"}:
                    print(mode, event, kwargs, flush=True)

            log("plan", mode=mode, manifest=sha(HERE / "frozen.sha256"), probe=sha(Path(__file__)),
                task=sha(Path(inspect.getfile(WindowTask))), protocol=sha(HERE / "revisions/WINDOW.md"))
            with guest(dest) as parts:
                asyncio.run(exercise(*parts, log, mode, target))


if __name__ == "__main__":
    main()
