"""Lifecycle checks with no model, video source or user input."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from skydive_desk.weights import LocalWeights


class WeightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.created = []
        self.closed = []

        @asynccontextmanager
        async def fixture(directory):
            worker = SimpleNamespace(
                proc=SimpleNamespace(returncode=None),
                startup=1.0,
                reused=False,
                closed=False,
                clear=AsyncMock(),
            )
            self.created.append(worker)
            try:
                yield worker
            finally:
                self.closed.append(worker)

        self.enterContext(patch("skydive_desk.weights.local_model", fixture))
        self.weights = LocalWeights("private")
        self.addAsyncCleanup(self.weights.close)

    async def test_reuse_only_after_reset(self):
        async with self.weights.session() as first:
            self.assertFalse(first.reused)
        first.clear.assert_awaited_once()
        async with self.weights.session() as again:
            self.assertIs(first, again)
            self.assertTrue(again.reused)
            self.assertFalse(self.closed)
        await self.weights.close()
        self.assertEqual(self.closed, [first])
        with self.assertRaises(RuntimeError):
            async with self.weights.session():
                self.fail()

    async def test_cancel_discards_pending_reply(self):
        ready = asyncio.Event()

        async def hold():
            async with self.weights.session():
                ready.set()
                await asyncio.Event().wait()

        job = asyncio.create_task(hold())
        await ready.wait()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.created[0].clear.assert_not_awaited()
        self.assertEqual(self.closed, self.created)
        async with self.weights.session() as fresh:
            self.assertFalse(fresh.reused)

    async def test_failed_reset_or_late_read_retires_process(self):
        with self.assertRaises(RuntimeError):
            async with self.weights.session() as worker:
                worker.clear.side_effect = RuntimeError("Incomplete reset")
        async with self.weights.session() as new:
            self.assertFalse(new.reused)
            new.closed = True
        self.assertEqual(self.created, self.closed)

    async def test_expiry(self):
        self.weights.idle_seconds = 0.01
        async with self.weights.session() as first:
            await asyncio.sleep(0.04)
            self.assertFalse(self.closed)
        await asyncio.wait_for(self.weights._expiry, 1)
        self.assertEqual([first], self.closed)
        async with self.weights.session() as second:
            self.assertIsNot(first, second)

    async def test_abort_while_reacquiring_clears_the_idle_worker(self):
        async with self.weights.session():
            pass
        timer = self.weights._expiry
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        disarming = asyncio.Event()

        async def cancelling():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                disarming.set()
                await asyncio.Event().wait()

        self.weights._expiry = asyncio.create_task(cancelling())
        await asyncio.sleep(0)

        async def borrow():
            async with self.weights.session():
                self.fail("Cancellation must precede reuse")

        job = asyncio.create_task(borrow())
        await asyncio.wait_for(disarming.wait(), 1)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(self.closed, self.created)
