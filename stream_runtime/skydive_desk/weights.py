"""One desktop may briefly retain model weights. Inference history never crosses tasks."""

import asyncio
from contextlib import asynccontextmanager
import time

from stream_decision.engine import local_model


class LocalWeights:
    def __init__(self, directory, *, idle_seconds=30):
        self.directory = directory
        self.idle_seconds = idle_seconds
        self._lock = asyncio.Lock()
        self._owner = self._worker = self._expiry = None
        self._closed = False
        self._until = 0

    async def _discard(self):
        owner, self._owner = self._owner, None
        self._worker = None
        if owner:
            cleanup = asyncio.create_task(owner.__aexit__(None, None, None))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.gather(cleanup, return_exceptions=True)
                raise

    async def _expire(self):
        await asyncio.sleep(max(0, self._until - time.monotonic()))
        async with self._lock:
            if self._expiry is asyncio.current_task():
                await self._discard()

    async def _disarm(self):
        timer, self._expiry = self._expiry, None
        if timer:
            if not timer.done():
                timer.cancel()
            try:
                await asyncio.gather(timer, return_exceptions=True)
            except asyncio.CancelledError:
                # The caller stopped between two leases, after cancelling expiry.
                # Do not leave an unattached process resident without a timer.
                await self._discard()
                raise

    @asynccontextmanager
    async def session(self):
        async with self._lock:
            if self._closed:
                raise RuntimeError("Desktop closed")
            started = time.monotonic()
            await self._disarm()
            worker = self._worker
            if worker and (worker.closed or worker.proc.returncode is not None or started >= self._until):
                await self._discard()
                worker = None
            if not worker:
                owner = local_model(self.directory)
                worker = await owner.__aenter__()
                self._owner, self._worker = owner, worker
            else:
                worker.startup = time.monotonic() - started
                worker.reused = True
            clean = False
            try:
                yield worker
                if not worker.closed and worker.proc.returncode is None:
                    # The C++ reset clears attention and recurrent state, token and
                    # position counts, sampler and eligibility to decode old logits.
                    await worker.clear()
                    clean = True
            finally:
                if clean:
                    self._until = time.monotonic() + self.idle_seconds
                    self._expiry = asyncio.create_task(self._expire())
                else:
                    # Interrupted or partially consumed pipe replies are never reused.
                    await self._discard()

    async def close(self):
        async with self._lock:
            self._closed = True
            await self._disarm()
            await self._discard()
