"""Reset a dedicated Calculator instance outside the timed task."""

import asyncio
import hashlib
import tempfile
from pathlib import Path

from trial import RAM, MacOSExecutor, Video, application, record

from skydive_agent.types import ActionCommand


async def clear(window):
    video = Video(window)
    video.app = "Calculator"
    video.native = MacOSExecutor()
    async with asyncio.TaskGroup() as group:
        live = group.create_task(video.live())
        await asyncio.wait_for(video.ready.wait(), 8)
        await asyncio.sleep(0.6)
        for _ in range(2):
            result = await video.guarded(
                ActionCommand("press", {"keys": ["escape"]}, "press escape"), None
            )
            if not result.ok or result.simulated:
                raise RuntimeError("Calculator reset failed")
            await asyncio.sleep(0.4)
        await asyncio.sleep(1)
        video.check(True)
        record(
            "prepared", digest=hashlib.sha256(video.latest.pixels.tobytes()).hexdigest()
        )
        live.cancel()


if __name__ == "__main__":
    assert RAM.is_mount()
    with (
        tempfile.TemporaryDirectory(dir=RAM) as tmp,
        application({"app": "Calculator"}, Path(tmp)) as win,
    ):
        asyncio.run(clear(win))
