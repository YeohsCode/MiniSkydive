"""Schedule a single live stream on media timestamps, including quiet periods."""

import asyncio
import time
from contextlib import aclosing


def flush_delay(schedule, now_ns):
    if schedule is None or not schedule.frames:
        return None
    head = schedule.frames[0]
    if head.callback_ns is None:
        raise ValueError("Live frames require a monotonic callback timestamp")
    remaining_ms = schedule.start + schedule.chunk_ms - head.pts_ms
    return max(0, (head.callback_ns - now_ns) / 1e9 + remaining_ms / 1000)


async def live_samples(source, current_schedule, *, require_boundary=False):
    """Return (callback, sampled, sealed chunks). A timer only seals existing data.

    Keep one read outstanding during silence. A voice interruption may replace
    the scheduler while waiting, so don't submit the previous task's tail.
    A consumer requiring complete media intervals must wait for the next
    media timestamp. A wall-clock timeout cannot prove that interval ended.
    """
    async with aclosing(source):
        pending = asyncio.create_task(anext(source))
        try:
            while True:
                schedule = current_schedule()
                delay = None if require_boundary else flush_delay(schedule, time.monotonic_ns())
                done, _ = await asyncio.wait([pending], timeout=delay)
                if not done:
                    if schedule is current_schedule():
                        yield None, False, schedule.finish()
                    continue
                try:
                    frame = pending.result()
                except StopAsyncIteration as exc:
                    raise RuntimeError("Window capture ended") from exc
                pending = asyncio.create_task(anext(source))
                schedule = current_schedule()
                if schedule is not None:
                    chunks = schedule.push(frame)
                    sampled = bool(
                        (schedule.frames and schedule.frames[-1] is frame)
                        or (chunks and chunks[-1].frames[-1] is frame)
                    )
                    yield frame, sampled, chunks
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
