"""Run MiniSkydive against explicitly bound, equal-size background windows only."""
import argparse
import asyncio
import io
import json
import time
from contextlib import aclosing
from dataclasses import replace

from PIL import Image, ImageChops

from helljumper.platforms.macos.capture import capture
from skydive_agent.actions.display_target import desktop_windows
from skydive_agent.actions.private_input import PrivateWindowInput, _check_background
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.config import load_config
from skydive_agent.types import ScreenFrame


async def run(cfg, targets, goal):
    available = {(window.pid, window.number): window for window in desktop_windows()[1]}
    windows = [available[pair] for pair in targets]
    if not 1 <= len(windows) <= 2 or len(set(windows)) != len(windows):
        raise ValueError("Specify one or two distinct background windows")
    display = windows[0].display
    if not display or any(window.display != display or window.bounds[2:] != windows[0].bounds[2:] for window in windows):
        raise ValueError("Windows must be the same size and on one display")
    for window in windows:
        _check_background(window)
    if cfg.llm.fallback_base_url or not cfg.llm.api_key():
        raise ValueError("Configure a primary model without fallback")
    cfg.agent.coord_space = "pixel"
    cfg.agent.auto_capture_screen = cfg.agent.proactive_screen_watch = False
    cfg.agent.allow_slow_bash = cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
    cfg.agent.batch_actions_max = 0
    cfg.agent.dry_run = False
    cfg.context.restore_recent_memory = cfg.context.persistent_desktop_memory = False
    executor = PrivateWindowInput(*windows)
    latest = None
    samples = {}
    updated = asyncio.Event()

    def current(seq):
        if latest is None or time.time() - latest.ts > 2:
            raise RuntimeError("Window stream unavailable")
        return replace(latest, seq=seq)

    runtime = SkyDiveRuntime(cfg, executor=executor, frame_provider=current, fact_provider=executor.facts,
                             observer_display=display if cfg.agent.minicpm_observer else None)

    async def watch(window):
        async with aclosing(capture(8, window=window.number, max_width=1280 // len(windows), capture_fps=8)) as stream:
            async for sample in stream:
                if sample.discontinuity:
                    raise RuntimeError("Window stream interrupted")
                _check_background(window)
                samples[window] = (time.monotonic(), sample.pixels)
                updated.set()
        raise RuntimeError("Window stream closed")

    async def compose():
        nonlocal latest
        previous = None
        while True:
            async with asyncio.timeout(3):
                await updated.wait()
            updated.clear()
            if len(samples) != len(windows):
                continue
            if any(time.monotonic() - stamp > 2 for stamp, _ in samples.values()):
                raise RuntimeError("Stale window stream")
            width, height = samples[windows[0]][1].size
            canvas = Image.new("RGB", (width * len(windows), height))
            for index, window in enumerate(windows):
                image = samples[window][1]
                if image.size != (width, height):
                    raise RuntimeError("Window dimensions changed")
                canvas.paste(image, (index * width, 0))
            pixels = canvas.convert("L").resize((160, 90))
            change = 1.0 if previous is None else sum(ImageChops.difference(previous, pixels).histogram()[20:]) / 14400
            previous = pixels
            buffer = io.BytesIO()
            canvas.save(buffer, "JPEG", quality=85)
            latest = ScreenFrame(buffer.getvalue(), *canvas.size, seq=latest.seq + 1 if latest else 1)
            if runtime.video_observer:
                runtime.video_observer.feed(latest, display, change)
            if change > 0:
                runtime.push_live_stream_update(frame=latest, change_ratio=change)
            await asyncio.sleep(0.06)

    try:
        async with asyncio.TaskGroup() as group:
            workers = [group.create_task(watch(window)) for window in windows]
            workers.append(group.create_task(compose()))
            async with asyncio.timeout(10):
                while latest is None:
                    await asyncio.sleep(0.02)
            result = await runtime.submit_text(goal)
            for worker in workers:
                worker.cancel()
        return {"session": runtime.session_id, "status": result["status"], "observer": result.get("video_observer")}
    finally:
        await runtime.aclose()
        executor.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--window", nargs=2, type=int, metavar=("PID", "WINDOW_ID"), action="append", required=True)
    parser.add_argument("--goal", required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(load_config("config.toml"), list(map(tuple, args.window)), args.goal))))
