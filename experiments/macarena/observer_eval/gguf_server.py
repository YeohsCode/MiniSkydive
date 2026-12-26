"""Private single-slot llama.cpp process. No downloads, tools or persistent cache."""
import asyncio
import os
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

MODEL = 'Qwen3.6-35B-A3B-Q4_K_M'
MODEL_FILE = MODEL + '.gguf'
PROJECTOR = 'mmproj-Qwen3.6-35B-A3B-BF16.gguf'


@asynccontextmanager
async def server(directory):
    binary = shutil.which('llama-server')
    weights, mm = (directory / name for name in (MODEL_FILE, PROJECTOR))
    if not (binary and weights.is_file() and mm.is_file()):
        raise FileNotFoundError('Need llama-server, Qwen3.6-35B-A3B Q4_K_M and its BF16 projector')
    with tempfile.TemporaryDirectory(prefix='svlm-', dir='/tmp') as tmp:
        sock = str(Path(tmp) / 'inference.sock')
        started = time.monotonic()
        env = {k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'LANG') if k in os.environ}
        child = await asyncio.create_subprocess_exec(
            binary, '--offline', '--host', sock, '--no-ui', '--alias', MODEL,
            '--model', str(weights), '--mmproj', str(mm), '--jinja', '--reasoning', 'off',
            '--ctx-size', '16384', '--parallel', '1', '--cache-ram', '0', '--no-context-shift',
            '--threads', '6', '--gpu-layers', 'all', '--log-colors', 'off',
            env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=sock),
                                         timeout=120, base_url='http://localhost') as client:
                async with asyncio.timeout(150):
                    while True:
                        if child.returncode is not None:
                            raise RuntimeError(f'llama-server exited {child.returncode}')
                        try:
                            reply = await client.get('/health')
                            if reply.status_code == 200:
                                break
                        except httpx.ConnectError:
                            pass
                        await asyncio.sleep(0.1)
                yield client, time.monotonic() - started
        finally:
            if child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 12)
                except TimeoutError:
                    child.kill()
                    await child.wait()
