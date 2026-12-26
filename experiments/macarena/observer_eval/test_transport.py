"""Exercise live asyncio pipes and loopback ASGI without running a model."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

import httpx
from terra import MODEL, Transport, VisionClient


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_teardown_reaps_blocked_reader_after_http_timeout(self):
        entered, released = asyncio.Event(), asyncio.Event()

        class Waiting(VisionClient):
            async def generate(self, *args, **kwargs):
                try:
                    entered.set()
                    yield await self.receive()
                finally:
                    released.set()

        adapter = Transport(lambda *_args, **_kw: None)
        client = adapter.client = Waiting(sys.executable, MODEL)
        self.addAsyncCleanup(client.close)
        client.temp = tempfile.TemporaryDirectory()
        path = Path(client.temp.name)
        child = client.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(15)", cwd=path,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(4):
            async with adapter.serve() as url:
                async with httpx.AsyncClient(timeout=0.35, trust_env=False) as http:
                    with self.assertRaises(httpx.ReadTimeout):
                        await http.post(
                            url + "/chat/completions",
                            headers={"Authorization": "Bearer " + adapter.key},
                            json={
                                "model": MODEL, "stream": False,
                                "messages": [
                                    {"role": "system", "content": "Check"},
                                    {"role": "user", "content": "Observe"},
                                ],
                            },
                        )
                    self.assertTrue(entered.is_set() and not released.is_set())
        self.assertTrue(released.is_set())
        self.assertIsNotNone(child.returncode)
        self.assertFalse(path.exists() or adapter.lock.locked())
        self.assertIsNone(client.proc)
        await adapter._shutdown()

    async def test_shutdown_prevents_a_queued_turn_from_reopening_cli(self):
        adapter = Transport(lambda *_args, **_kw: None)
        start = asyncio.Event()

        async def request():
            async with adapter._connection():
                start.set()
                await asyncio.Event().wait()

        owner = asyncio.create_task(request())
        await start.wait()
        waiting = asyncio.create_task(request())
        await asyncio.sleep(0)
        await asyncio.wait_for(adapter._shutdown(), 1)
        with self.assertRaises(asyncio.CancelledError):
            await owner
        with self.assertRaisesRegex(RuntimeError, "shutting down"):
            await waiting
        self.assertFalse(adapter.lock.locked())
