"""Private multimodal worker. Frame writes and decision reads use distinct messages."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
BINARY = ROOT / "runs/stream-decision/worker"
MODEL = "Qwen3.6-35B-A3B-Q4_K_M.gguf"
PROJECTOR = "mmproj-Qwen3.6-35B-A3B-BF16.gguf"


@dataclass(frozen=True)
class Reading:
    used: int
    pos: int
    added: int
    visual: int
    seconds: float
    first: float
    text: str


def literal(text):
    if "\0" in text or "<|" in text or "<__media__>" in text:
        raise ValueError("Control token in payload")
    return text


class Worker:
    def __init__(self, proc, capacity, startup):
        self.proc = proc
        self.capacity = capacity
        self.startup = startup
        self.used = self.pos = 0
        self.closed = False
        self.reused = False
        self.lock = asyncio.Lock()

    async def call(self, header, body=b""):
        if self.closed:
            raise RuntimeError("The worker is unavailable")
        try:
            async with asyncio.timeout(90):
                self.proc.stdin.write(header.encode("ascii") + b"\n" + body)
                await self.proc.stdin.drain()
                reply = await self.proc.stdout.readline()
                if not reply.startswith(b"OK "):
                    raise RuntimeError("Local decode failed or context exhausted")
                used, pos, added, visual, seconds, first, n = reply.split()[1:]
                if not 0 <= int(n) <= 1024 * 8192:
                    raise ValueError("Invalid message size")
                text = (await self.proc.stdout.readexactly(int(n))).decode("utf-8")
                row = Reading(
                    int(used), int(pos), int(added), int(visual), float(seconds), float(first), text
                )
                if header == "reset":
                    if row.used or row.pos:
                        raise RuntimeError("Incomplete reset")
                elif (
                    row.used != self.used + row.added or not self.pos <= row.pos <= row.used <= self.capacity
                ):
                    raise RuntimeError("Context position mismatch")
                self.used, self.pos = row.used, row.pos
                return row
        except BaseException:
            # A cancelled read can leave a late reply on the pipe. Never reuse it.
            self.closed = True
            raise

    async def append(self, text):
        data = text.encode("utf-8")
        return await self.call(f"append {len(data)}", data)

    async def clear(self):
        async with self.lock:
            await self.call("reset")

    async def reset(self, system):
        async with self.lock:
            await self.call("reset")
            return await self.append(
                "<|im_start|>system\n" + literal(system) + "<|im_end|>\n<|im_start|>user\n"
            )

    async def ingest(self, label: str, image: Image.Image):
        if image.mode != "RGB":
            raise ValueError("Expected RGB stream")
        data = literal(label).encode("utf-8")
        async with self.lock:
            return await self.call(f"frame {len(data)} {image.width} {image.height}", data + image.tobytes())

    async def decide(self, question, limit=96, *, grammar=None):
        # No image argument. The worker samples directly from the resident state.
        rules = grammar.encode("utf-8") if grammar is not None else b""
        if grammar is not None and (not 1 <= len(rules) <= 16384 or b"\0" in rules):
            raise ValueError("Invalid grammar")
        async with self.lock:
            prompt = await self.append(
                literal(question) + "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
            )
            result = (
                await self.call(f"constrain {limit} {len(rules)}", rules)
                if rules
                else await self.call(f"generate {limit}")
            )
            if result.added >= limit or not result.text.strip():
                self.closed = True
                raise RuntimeError("Truncated or empty decision")
            tail = await self.append("<|im_end|>\n<|im_start|>user\n")
            return result.text, prompt, result, tail


@asynccontextmanager
async def local_model(directory: Path, capacity=16384):
    paths = [BINARY, directory / MODEL, directory / PROJECTOR]
    if not all(path.is_file() for path in paths):
        raise FileNotFoundError("Build worker and supply the two local GGUF files")
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *map(str, paths),
        str(capacity),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=65536,
    )
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), 150)
        if line.split() != [b"READY", str(capacity).encode(), b"1"]:
            raise RuntimeError("Expected a single local hybrid model context")
        yield Worker(proc, capacity, time.monotonic() - started)
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 8)
            except TimeoutError:
                proc.kill()
                await proc.wait()
