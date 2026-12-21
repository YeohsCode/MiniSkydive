from helljumper.contracts import Frame, VideoChunk


class ChunkScheduler:
    """Keep the first sample per slot by default. Discontinuities close the old epoch without padding it."""

    def __init__(self, fps: int, chunk_ms: int, *, immediate=False, keep_all=False):
        if not (1 <= fps <= 240 and 1 <= chunk_ms <= 60000):
            raise ValueError("fps must be 1..240, chunk-ms 1..60000")
        if immediate and (keep_all or fps * chunk_ms != 1000):
            raise ValueError("Immediate chunks require one sample per slot")
        self.keep_all = keep_all
        self.immediate = immediate
        self.fps = fps
        self.chunk_ms = chunk_ms
        self.frames = []
        self.last = None
        self.cancelled = False

    def _seal(self, end):
        chunk = VideoChunk(
            self.start,
            end,
            tuple(self.frames),
            end == self.start + self.chunk_ms,
            self.reset,
        )
        self.frames = []
        self.reset = None
        return chunk

    def push(self, frame: Frame) -> list[VideoChunk]:
        if self.cancelled:
            return []
        t = frame.pts_ms
        if t < 0:
            raise ValueError("negative timestamp")
        result = []
        prev = self.last
        reason = frame.discontinuity
        if prev:
            if t < prev.pts_ms:
                reason = "clock_rewind"
            elif (prev.window, prev.pixels.size, prev.scale) != (
                frame.window,
                frame.pixels.size,
                frame.scale,
            ):
                reason = "source_changed"
            elif (t - self.origin) * self.fps // 1000 > self.slot + 1:
                reason = reason or "missing_samples"
        if prev is None or reason:
            if self.frames:
                result.extend(self.finish())
            self.origin = self.start = t
            self.reset = reason
            self.slot = -1
        self.last = frame
        slot = (t - self.origin) * self.fps // 1000
        if self.frames and t >= self.start + self.chunk_ms:
            result.append(self._seal(self.start + self.chunk_ms))
        if self.keep_all or slot > self.slot:
            self.slot = slot
            self.start = (
                self.origin + (t - self.origin) // self.chunk_ms * self.chunk_ms
            )
            if self.immediate:
                # One sample completes this slot. Do not wait for another callback.
                result.append(
                    VideoChunk(
                        t, t + max(1, frame.duration_ms), (frame,), True, self.reset
                    )
                )
                self.reset = None
            else:
                self.frames.append(frame)
        return result

    def finish(self) -> list[VideoChunk]:
        if not self.frames:
            return []
        end = self.last.pts_ms + max(1, self.last.duration_ms)
        return [self._seal(min(end, self.start + self.chunk_ms))]

    def cancel(self):
        self.cancelled = True
        self.frames.clear()
        self.last = None
