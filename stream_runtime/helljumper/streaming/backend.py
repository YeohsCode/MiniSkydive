import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from helljumper.contracts import UserCommand, VisualEvent
from helljumper.models.weights import BACKENDS, MINICPM, verify

from .scheduler import ChunkScheduler

PROBE_QUESTION = (
    "Quote the current input-field values and any open menu or modal text. "
    "Preserve visible text exactly. Use page headings only if no such controls are visible. "
    "Do not infer values from the task goal, button names or previous frames."
)


def precision(name, bits, *, compact=False):
    if compact and (name != "efficientstream-mlx" or bits != 4):
        raise ValueError("Compact mode requires EfficientStream with --bits 4")
    if name == MINICPM:
        if bits not in (4, None):
            raise ValueError("MiniCPM-o checkpoint is already quantized at 4 bits")
        return 4
    return 16 if bits is None else bits


def load(
    name, window_ms, bits=None, max_pixels=230400, reuse_visual=False, compact=False
):
    bits = precision(name, bits, compact=compact)
    from helljumper.platforms.macos.memory import require_headroom

    if name not in BACKENDS:
        raise ValueError(f"No streaming adapter for {name}")
    path = verify(name)
    if name == MINICPM:
        if reuse_visual:
            raise ValueError("MiniCPM-o only extends explicit ScreenCaptureKit idle samples")
        from helljumper.models.minicpm_mlx import MiniCPMStream

        return MiniCPMStream(path, window_ms, max_pixels)
    require_headroom()
    from helljumper.models.efficientstream_mlx import Engine

    return Engine(
        name,
        path,
        window_ms,
        bits=bits,
        max_pixels=max_pixels,
        reuse_visual=reuse_visual,
        compact=compact,
    )


class Backend:
    """All lifecycle and submit calls run on one event loop. Only the worker touches MLX."""

    def __init__(
        self,
        name,
        *,
        bits=None,
        max_pixels=230400,
        reuse_visual=False,
        bridge_ms=0,
        compact=False,
    ):
        if name not in BACKENDS:
            raise ValueError(f"No real streaming adapter for {name}")
        self.bridge_ms = bridge_ms
        self.previous_chunk = None
        self.max_pixels = max_pixels
        self.reuse_visual = reuse_visual
        self.bits = precision(name, bits, compact=compact)
        self.compact = compact
        self.name = name
        self.command = UserCommand(0, "")
        self.stop = threading.Event()
        self.closed = False
        self.fault = None
        self.reset = "session_start"
        self.commit = 0
        self.committed = None
        self.published = None
        self.updated = asyncio.Event()

    def scheduler(self, fps, chunk_ms):
        return ChunkScheduler(fps, chunk_ms)

    async def start(self, config):
        if config.capacity < 1:
            raise ValueError("queue capacity must be positive")
        self.config = config
        self.loop = asyncio.get_running_loop()
        self.inbox = asyncio.Queue(config.capacity)
        self.outbox = asyncio.Queue()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inference")
        try:
            self.engine = await self.loop.run_in_executor(
                self.worker,
                load,
                self.name,
                config.window_ms,
                self.bits,
                self.max_pixels,
                self.reuse_visual,
                self.compact,
            )
        except BaseException:
            self.worker.shutdown()
            raise
        self.task = asyncio.create_task(self._run())

    def _event(self, chunk, cmd, kind, metrics, raw=None, comparison=None):
        last = chunk.frames[-1]
        self.outbox.put_nowait(
            VisualEvent(
                self.config.session,
                cmd.generation,
                self.name,
                kind,
                last.window,
                last.frame,
                last.pts_ms,
                chunk.start_ms,
                chunk.end_ms,
                metrics,
                raw,
                comparison=comparison,
            )
        )

    async def append(self, chunk):
        if self.closed or self.stop.is_set():
            raise RuntimeError("Session inactive")
        if self.fault:
            raise self.fault
        if not chunk.frames:
            raise ValueError("Empty chunk")
        if self.inbox.full():
            # Flush the stale backlog together so the next retained chunk starts a new epoch.
            lost_reset = None
            while not self.inbox.empty():
                dropped, cmd, _, _ = self.inbox.get_nowait()
                self.inbox.task_done()
                if dropped.reset and dropped.reset != "backpressure":
                    lost_reset = dropped.reset
                self._event(
                    dropped,
                    cmd,
                    "gap",
                    {"reason": "backpressure", "dropped": len(dropped.frames)},
                )
            self.reset = (lost_reset if self.bridge_ms else None) or "backpressure"
        if self.reset:
            chunk = replace(chunk, reset=chunk.reset or self.reset)
            self.reset = None
        self.inbox.put_nowait((chunk, self.command, self.stop, time.monotonic_ns()))

    async def instruct(self, command):
        if command.generation <= self.command.generation or self.closed:
            raise ValueError("Generation must advance")
        await self.cancel(self.command.generation)
        self.command = command
        self.stop = threading.Event()

    async def cancel(self, generation):
        if generation != self.command.generation:
            return
        self.stop.set()
        self.updated.set()
        while not self.inbox.empty():
            self.inbox.get_nowait()
            self.inbox.task_done()
        self.reset = "new_task"

    def _update(self, chunk, command, stop):
        start = time.monotonic_ns()
        # A short queue gap need not erase the user goal and visual context.
        # Window switches, task changes and explicit discontinuities always reset.
        prev = self.previous_chunk
        first = chunk.frames[0]
        bridged = (
            self.bridge_ms > 0
            and chunk.reset == "backpressure"
            and prev is not None
            and prev[0] == command.generation
            and prev[1] == first.window
            and prev[2] == first.pixels.size
            and prev[3] == first.scale
            and not first.discontinuity
            and 0 < first.pts_ms - prev[4] <= self.bridge_ms
        )
        if bridged:
            chunk = replace(chunk, reset=None)
        if chunk.reset:
            self.engine.reset()
        self.committed = None
        kind, raw, metrics = self.engine.update(chunk, command, stop)
        last = chunk.frames[-1]
        self.previous_chunk = (
            command.generation,
            last.window,
            last.pixels.size,
            last.scale,
            last.pts_ms,
        )
        if bridged:
            metrics["bridged_gap_ms"] = first.pts_ms - prev[4]
        metrics.update(
            update_ms=round((time.monotonic_ns() - start) / 1e6, 3),
            frames=[f.frame for f in chunk.frames],
            idle_frames=sum(f.idle for f in chunk.frames),
            complete=chunk.complete,
            reset=chunk.reset,
        )
        self.commit += 1
        metrics["commit"] = self.commit
        if last.callback_ns is not None:
            metrics["callback_ns"] = last.callback_ns
            metrics["callback_to_commit_ms"] = round(
                (time.monotonic_ns() - last.callback_ns) / 1e6, 3
            )
        self.committed = (
            command.generation,
            last,
            self.commit,
            getattr(self.engine, "page_index", 0),
        )
        return kind, raw, metrics, start, getattr(self.engine, "last_comparison", None)

    async def _run(self):
        while True:
            item = await self.inbox.get()
            try:
                if item is None:
                    return
                chunk, cmd, stop, submit = item
                if stop.is_set() or self.fault:
                    continue
                kind, raw, metrics, start, comparison = await self.loop.run_in_executor(
                    self.worker, self._update, chunk, cmd, stop
                )
                if not stop.is_set():
                    metrics.update(
                        queue_ms=round((start - submit) / 1e6, 3),
                        sealed_ns=submit,
                        event_ns=time.monotonic_ns(),
                    )
                    self.published = (cmd.generation, chunk.frames[-1].frame)
                    self.updated.set()
                    self._event(chunk, cmd, kind, metrics, raw, comparison)
            except InterruptedError as error:
                if not stop.is_set():
                    self.fault = error
                    self.outbox.put_nowait(None)
            except Exception as error:  # noqa: BLE001 - propagate worker errors on drain
                self.fault = error
                self.outbox.put_nowait(None)
                self.updated.set()
            finally:
                self.inbox.task_done()

    async def events(self):
        while (event := await self.outbox.get()) is not None:
            if event.generation == self.command.generation and not self.stop.is_set():
                yield event
        if self.fault:
            raise self.fault

    async def probe(self, minimum_frame):
        """Read the latest committed stream state on the same worker as update()."""
        if self.fault:
            raise self.fault
        if self.name not in ("efficientstream-mlx", MINICPM) or self.closed:
            return None
        stop = self.stop
        generation = self.command.generation

        def branch():
            if (
                stop.is_set()
                or not self.previous_chunk
                or self.previous_chunk[0] != generation
            ):
                return None
            frame = self.engine.last_frame
            if frame is None or frame.frame < minimum_frame:
                return None
            text = self.engine.stream_question(PROBE_QUESTION, limit=28, stop=stop)
            return frame.frame, frame.pts_ms, text

        answer = await self.loop.run_in_executor(self.worker, branch)
        return None if stop.is_set() else answer

    async def query(self, question, minimum_frame=0, *, timeout=3, limit=96):
        """Branch from a committed visual cache. Never accept an image argument."""
        if not isinstance(question, str) or not 0 < len(question) <= 2000:
            raise ValueError("Invalid cache question")
        if type(minimum_frame) is not int or minimum_frame < 0:
            raise ValueError("Invalid minimum source frame")
        if self.name not in ("efficientstream-mlx", MINICPM):
            raise ValueError("This backend does not support committed video queries")
        if not 0 < timeout <= 30 or not 1 <= limit <= 128:
            raise ValueError("Invalid query budget")
        generation, parent_stop = self.command.generation, self.stop
        cancelled = threading.Event()

        class Stop:
            def is_set(self):
                return parent_stop.is_set() or cancelled.is_set()

        token = Stop()
        began = time.monotonic_ns()

        def branch():
            if token.is_set():
                raise InterruptedError("Cache question cancelled")
            committed = self.committed
            if (
                not committed
                or committed[0] != generation
                or committed[1].frame < minimum_frame
            ):
                return None
            _, frame, commit, page = committed
            calls = self.engine.vision_calls
            text = self.engine.stream_question(question, limit=limit, stop=token)
            extra = self.engine.vision_calls - calls
            if extra:
                raise RuntimeError("Cache question unexpectedly encoded images")
            return {
                "generation": generation,
                "frame": frame.frame,
                "pts_ms": frame.pts_ms,
                "window": frame.window,
                "callback_ns": frame.callback_ns,
                "commit": commit,
                "page": page,
                "text": text,
                "finish_reason": self.engine.last_answer["finish_reason"],
                "additional_vision_calls": extra,
                "latency_ms": (time.monotonic_ns() - began) / 1e6,
            }

        try:
            async with asyncio.timeout(timeout):
                while True:
                    if self.fault:
                        raise self.fault
                    if self.closed or token.is_set():
                        raise InterruptedError("Streaming generation ended")
                    self.updated.clear()
                    # Only the worker reads the mutable cache. A new prefill
                    # cannot hide a published commit from a queued query.
                    current = self.published
                    if (
                        current
                        and current[0] == generation
                        and current[1] >= minimum_frame
                    ):
                        result = await self.loop.run_in_executor(self.worker, branch)
                        if result is not None:
                            if token.is_set():
                                raise InterruptedError("Cache question cancelled")
                            return result
                    await self.updated.wait()
        finally:
            cancelled.set()

    async def drain(self):
        await self.inbox.join()
        if self.fault:
            raise self.fault

    def _release(self):
        self.engine.reset()
        self.engine = None

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            await self.inbox.join()
            self.inbox.put_nowait(None)
            await self.task
            await self.loop.run_in_executor(self.worker, self._release)
        finally:
            self.worker.shutdown()
            self.outbox.put_nowait(None)
        if self.fault:
            raise self.fault
