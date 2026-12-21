"""Exercise the release's actual duplex protocol separately from native MLX."""

import asyncio
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from functools import partial

from helljumper.models.minicpm_duplex import DuplexSession
from helljumper.models.weights import MANIFEST, MINICPM
from helljumper.platforms.macos.capture import capture
from helljumper.platforms.macos.desktop import window_by_id
from helljumper.platforms.macos.visibility import visibility
from helljumper.streaming.live import live_samples
from helljumper.streaming.scheduler import ChunkScheduler

from skydive_agent.stream_session import ANCHOR, log


async def run(number, goal):
    window = window_by_id(number)
    scheduler = ChunkScheduler(4, 1000)
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as worker:

        async def call(fn, *args, **kwargs):
            return await loop.run_in_executor(worker, partial(fn, *args, **kwargs))

        model = await call(DuplexSession, ANCHOR)
        log(
            "configuration",
            checkpoint=MANIFEST[MINICPM],
            protocol="OpenBMB",
            goal=goal,
            execute=False,
        )
        try:
            chunks = []
            async with aclosing(
                live_samples(capture(4, number), lambda: scheduler)
            ) as stream:
                async for frame, selected, ready in stream:
                    if selected:
                        cover, front = visibility(window)
                        if cover >= 1 or window_by_id(number) != window:
                            raise ValueError("Window obscured or changed")
                        log(
                            "source",
                            frame=frame.frame,
                            pts_ms=frame.pts_ms,
                            covered=cover,
                            front=front,
                        )
                    for chunk in ready:
                        if chunk.reset:
                            raise ValueError("Capture gap")
                        chunks.append(
                            loop.run_in_executor(worker, model.advance, chunk.frames)
                        )
                    if len(chunks) >= 2:
                        break
            for item in chunks:
                log(**await item)
            q = (
                "Identify the visible control and its center in 0..1000 window coordinates for this request. Do not act. "
                + goal
            )
            try:
                answer = await call(model.advance, question=q)
            except RuntimeError as error:
                log("official_unavailable", question=q, error=str(error))
                raise SystemExit(2) from error
            log(
                **answer,
                question=q,
                source_age_ms=(time.monotonic_ns() - model.last.callback_ns) / 1e6,
            )
        finally:
            await call(model.close)


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1]), sys.argv[2]))
