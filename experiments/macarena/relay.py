"""Nonblocking bridge from continuous observer refreshes to SkyDiveRuntime."""


class ChangeRelay:
    def __init__(self, push, encode, difference, log):
        self.push = push
        self.encode = encode
        self.difference = difference
        self.log = log
        self.reference = None
        self.last_push = None

    def seen(self, frame):
        self.reference = frame

    def refresh(self, event, frame, now_ns):
        ref = self.reference
        if ref is None or not ref.frame < event.frame <= frame.frame:
            return
        age = now_ns - event.metrics["callback_ns"]
        lag = now_ns - frame.callback_ns
        if not 0 <= lag <= age <= 2_500_000_000 or lag > 500_000_000:
            return
        if self.last_push is not None and now_ns - self.last_push < 500_000_000:
            return
        ratio = self.difference(ref.pixels, frame.pixels)
        if ratio < 0.02:
            return
        self.push(frame=self.encode(frame, frame.frame), change_ratio=ratio)
        self.log(
            "live_push",
            commit=event.metrics["commit"],
            frame=event.frame,
            previous=ref.frame,
            current=frame.frame,
            ratio=ratio,
            age_ms=age / 1e6,
            lag_ms=lag / 1e6,
            checked_ns=now_ns,
        )
        self.last_push = now_ns
        self.seen(frame)
