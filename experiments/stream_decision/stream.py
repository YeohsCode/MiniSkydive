"""A bounded, independently clocked producer and one writer to a model's live state."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from PIL import Image, ImageChops


@dataclass(frozen=True)
class View:
    seq: int
    pts: int
    stamp: int
    pixels: Image.Image
    change: int
    gap: int

    @property
    def frame(self):
        return self.seq

    @property
    def callback_ns(self):
        return self.stamp


def crop_change(previous, image, padding=48):
    """Find one lossless area of change on the input grid, padded for context."""
    if previous is None:
        return None
    bounds = ImageChops.difference(previous, image).getbbox()
    if bounds is None:
        return None
    x0, y0, x1, y1 = bounds
    w, h = image.size
    box = max(x0 - padding, 0), max(y0 - padding, 0), min(x1 + padding, w), min(y1 + padding, h)
    return box if (box[2] - box[0]) * (box[3] - box[1]) < w * h / 2 else None


class VideoState:
    """Single asyncio owner. One pending change plus the image being processed.

    Input is driven solely by media callbacks. Asking a question cannot append
    an image, trigger screen capture, or reconstruct the prior chat history.
    """

    def __init__(self, model, system, *, mode="full", width=512, hz=4, log=None, reserve=2304, grammar=None):
        if mode not in ("full", "delta", "last") or not 1 <= hz <= 24 or not 192 <= width <= 1280:
            raise ValueError("Invalid video settings")
        self.model, self.system, self.mode = model, system, mode
        self.width, self.period = width, 1 / hz
        self.log = log or (lambda *_args, **_kw: None)
        self.reserve = reserve
        self.grammar = grammar
        self.pending = self.latest = self.applied = self.basis = None
        self.window = None
        self.changed = self.gaps = self.overwritten = self.duplicates = 0
        self.writes = self.epoch = self.since_full = 0
        self._wake = asyncio.Event()
        self._updated = asyncio.Event()
        self._serial = asyncio.Lock()
        self._failure = None
        self._closed = False
        self._started = False
        self._running = False

    def feed(self, frame):
        """Same callback contract as MacArena Video.live. Never blocks on inference."""
        if self._closed:
            raise RuntimeError("Stream ended")
        old = self.latest
        if (
            frame.callback_ns is None
            or frame.pixels.mode != "RGB"
            or (
                old
                and (
                    frame.frame <= old.seq
                    or frame.callback_ns < old.stamp
                    or frame.pts_ms < old.pts
                    or frame.pixels.size != old.pixels.size
                    or frame.window != self.window
                )
            )
        ):
            raise ValueError("Video source or order changed")
        self.window = frame.window
        self.gaps += int(bool(frame.discontinuity))
        same = bool(
            old and not frame.discontinuity and (old.pixels is frame.pixels or old.pixels == frame.pixels)
        )
        self.changed += int(not same)
        self.latest = View(
            frame.frame, frame.pts_ms, frame.callback_ns, frame.pixels, self.changed, self.gaps
        )
        if same:
            self.duplicates += 1
            return
        if self.pending is not None:
            self.overwritten += 1
            self.log("coalesce", dropped=self.pending.seq, incoming=frame.frame)
        self.pending = self.latest
        self._wake.set()

    async def start(self):
        if self._started:
            raise RuntimeError("One writer per session")
        self._started = True
        info = await self.model.reset(self.system)
        self.log("context", epoch=0, used=info.used, reason="initial")

    async def run(self):
        if not self._started or self._running or self._closed:
            raise RuntimeError("One initialized writer per session")
        self._running = True
        next_slot = 0
        try:
            while True:
                await self._wake.wait()
                delay = next_slot - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                async with self._serial:
                    view, self.pending = self.pending, None
                    self._wake.clear()
                    next_slot = time.monotonic() + self.period
                    await self._write(view)
                    self.applied = view
                    self._updated.set()
                # Allow a waiting question to take the lock once its target
                # revision is resident, even on a continuously changing desktop.
                await asyncio.sleep(0)
        except Exception as exc:
            self._failure = exc
            raise
        finally:
            self._closed = True
            self._updated.set()

    async def _write(self, view):
        prev = self.applied
        reason = None
        if prev and self.mode == "last":
            reason = "control"
        elif prev and view.gap != prev.gap:
            reason = "gap"
        elif self.model.used + self.reserve > self.model.capacity:
            reason = "capacity"
        if reason:
            self.epoch += 1
            self.basis = None
            msg = (
                self.system
                if reason == "control"
                else self.system + "\nOlder video context lost. Recheck current state."
            )
            info = await self.model.reset(msg)
            self.log("context", epoch=self.epoch, used=info.used, reason=reason)
            prev = None
        w, h = view.pixels.size
        box = None
        if self.mode == "delta" and prev and self.since_full < 7:
            box = crop_change(prev.pixels, view.pixels)
        if box:
            image = view.pixels.crop(box)
            label = f"At {view.pts}ms changed rectangle {box} of {w}x{h} (left,top,right,bottom): "
            self.since_full += 1
        else:
            image = view.pixels
            if w > self.width:
                image = image.resize((self.width, round(h * self.width / w)), Image.Resampling.LANCZOS)
            label = f"At {view.pts}ms full view of {w}x{h}: "
            self.since_full = 0
        start = time.monotonic_ns()
        info = await self.model.ingest(label, image)
        if not info.visual:
            raise ValueError("Frame did not add any visual tokens")
        self.writes += 1
        self.log(
            "prefill",
            frame=view.seq,
            pts=view.pts,
            revision=view.change,
            epoch=self.epoch,
            pixels=image.size,
            region=box,
            visual=info.visual,
            used=info.used,
            pos=info.pos,
            added=info.added,
            engine_s=info.seconds,
            wait_s=(start - view.stamp) / 1e9,
            age_s=(time.monotonic_ns() - view.stamp) / 1e9,
        )

    async def barrier(self):
        """Wait for the video at invocation time, without chasing later changes."""
        target = self.latest.change if self.latest else 1
        while not self._closed and (self.applied is None or self.applied.change < target):
            self._updated.clear()
            await self._updated.wait()
        if self._closed:
            raise RuntimeError("Video state unavailable") from self._failure

    async def ask(self, text, limit=96):
        start = time.monotonic_ns()
        target = self.latest
        await self.barrier()
        async with self._serial:
            if self._closed or self.model.used + len(text.encode()) + limit + 64 >= self.model.capacity:
                raise RuntimeError("No current video context with space for a response")
            self.basis = None
            view = self.applied
            # A matching idle callback can prove a previously written image
            # is still current after a tool result, even if the cursor blinks
            # while this request is waiting for the writer lock.
            if target and target.change == view.change:
                view = target
            if self.latest.change == view.change:
                view = self.latest
            before = self.model.used
            begin = time.monotonic_ns()
            kwargs = {"grammar": self.grammar} if self.grammar is not None else {}
            answer, prompt, output, tail = await self.model.decide(text, limit, **kwargs)
            if prompt.visual or output.visual or tail.visual:
                raise RuntimeError("Decision path injected an image")
            self.basis = view
            self.log(
                "decision",
                frame=view.seq,
                revision=view.change,
                epoch=self.epoch,
                before=before,
                used=tail.used,
                generated=output.added,
                wait_s=(begin - start) / 1e9,
                model_first_s=prompt.seconds + output.first,
                total_s=(time.monotonic_ns() - start) / 1e9,
                stale=not self.current(),
            )
            return answer

    def current(self):
        return bool(
            not self._closed
            and self.latest
            and self.basis
            and 0 <= time.monotonic_ns() - self.latest.stamp < 1_500_000_000
            and self.basis.change == self.latest.change
        )

    def stats(self):
        return dict(
            changes=self.changed,
            prefilled=self.writes,
            coalesced=self.overwritten,
            repeated=self.duplicates,
            gaps=self.gaps,
            resets=self.epoch,
            used=self.model.used,
        )
