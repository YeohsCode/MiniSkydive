"""Evidence-only screen changes. Nothing here can issue or approve an input."""

from dataclasses import dataclass

POINTER = {"click", "right_click", "double_click", "drag", "scroll", "mouse_down"}
FOCUS = {"type", "press", "hotkey"}


@dataclass(frozen=True)
class Change:
    source: object
    arrived_ns: int
    commit: int

    @property
    def frame(self):
        return self.source.frame

    @property
    def source_ns(self):
        return self.source.callback_ns


class ChangeGate:
    """Latch invalidation on arrival. Recheck against the actual model image before dispatch."""

    def __init__(self, difference, log):
        self.diff = difference
        self.log = log
        self.previous = self.basis = self.latest = self.cut = None
        self.request = 0

    def reset(self):
        self.latest = self.cut = None

    @staticmethod
    def _eligible(ref, current, change, now):
        return (
            ref is not None
            and change is not None
            and ref.window == change.source.window == current.window
            and ref.pixels.size == change.source.pixels.size == current.pixels.size
            and ref.frame < change.frame <= current.frame
            and ref.callback_ns < change.source_ns <= current.callback_ns
            and 0 <= now - current.callback_ns <= 500_000_000
        )

    def begin(self, request, basis, now, fast):
        self.request = request
        self.previous, self.basis = self.basis, basis
        self.cut = None
        change = self.latest
        if (
            basis is not None
            and self._eligible(self.previous, basis, change, now)
            and 0 <= now - change.source_ns <= 2_500_000_000
        ):
            ratio = self.diff(self.previous.pixels, basis.pixels)
            source_ratio = self.diff(self.previous.pixels, change.source.pixels)
            if min(ratio, source_ratio) >= 0.02:
                self.log(
                    "hint",
                    request=request,
                    commit=change.commit,
                    ratio=ratio,
                    source_ratio=source_ratio,
                    frame=change.frame,
                    basis=basis.frame,
                    fast=fast,
                )
                return "The screen changed since the previous view. Check the latest image."
        return None

    def receive(self, change, current, now):
        if (
            not 0 <= now - change.source_ns <= 2_500_000_000
            or not 0 <= now - current.callback_ns <= 500_000_000
            or change.arrived_ns > now
            or change.source_ns > change.arrived_ns
            or change.frame > current.frame
            or change.source_ns > current.callback_ns
            or self.latest
            and change.frame <= self.latest.frame
        ):
            return
        self.latest = change
        if not self._eligible(self.basis, current, change, now):
            return
        source_ratio = self.diff(self.basis.pixels, change.source.pixels)
        ratio = self.diff(self.basis.pixels, current.pixels)
        if min(source_ratio, ratio) >= 0.02:
            self.cut = change
            self.log(
                "latched",
                request=self.request,
                commit=change.commit,
                ratio=ratio,
                source_ratio=source_ratio,
                frame=change.frame,
                basis=self.basis.frame,
                current=current.frame,
            )

    def veto(self, cmd, current, now):
        if cmd.verb not in POINTER | FOCUS or not self._eligible(
            self.basis, current, self.cut, now
        ):
            return False
        ratio = self.diff(self.basis.pixels, current.pixels)
        if ratio < 0.02:
            return False
        local = None
        if cmd.verb in POINTER:
            x = cmd.args.get("x", cmd.args.get("x1"))
            y = cmd.args.get("y", cmd.args.get("y1"))
            width, height = current.pixels.size
            if x is None or y is None or not (0 <= x < width and 0 <= y < height):
                return False  # the common executor rejects invalid coordinates
            box = (
                max(0, x - 32),
                max(0, y - 32),
                min(width, x + 32),
                min(height, y + 32),
            )
            local = self.diff(self.basis.pixels.crop(box), current.pixels.crop(box))
            source_local = self.diff(
                self.basis.pixels.crop(box), self.cut.source.pixels.crop(box)
            )
            if min(local, source_local) < 0.08:
                return False
        self.log(
            "veto",
            request=self.request,
            commit=self.cut.commit,
            basis=self.basis.frame,
            source=self.cut.frame,
            arrival=self.cut.arrived_ns,
            current=current.frame,
            local=local,
            ratio=ratio,
            verb=cmd.verb,
        )
        return True
