"""Run MiniSkydive on a single explicitly selected macOS video stream.

The visual main model handles planning, grounding and review. Only the
continuous observer can supply change events, never actions or approval.
"""

import asyncio
import io
import time
from collections import OrderedDict
from contextlib import aclosing

from PIL import ImageChops
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.config import AppConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame

from .attachments import Attachments
from .changes import Change, ChangeGate
from .terra import BINARY, MODEL, VisionClient, flatten


def difference(a, b):
    delta = ImageChops.difference(a.convert("L"), b.convert("L"))
    return sum(delta.histogram()[25:]) / (a.width * a.height)


def ordinary_window(pid):
    """A pinned window may still be behind a foreground permission panel."""
    from AppKit import NSWorkspace
    from skydive_agent.agent.speculative import checked_probe, probe_macos_state

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if not app or app.processIdentifier() != pid or not app.bundleIdentifier():
        return False
    if str(app.bundleIdentifier()) in {
        "com.apple.UserNotificationCenter", "com.apple.CoreServicesUIAgent", "com.apple.SecurityAgent",
        "com.apple.systempreferences", "com.apple.loginwindow", "com.apple.Terminal",
        "com.googlecode.iterm2", "com.apple.ScriptEditor2",
    }:
        return False
    state = checked_probe(lambda: probe_macos_state(timeout_s=.4))
    return state.get("modal_visible") is False and state.get("app_frontmost") == app.localizedName()


def window_command(cmd, size):
    """Translate only the restricted verbs already allowed by window dispatch."""
    args = cmd.args
    if cmd.verb in {"click", "right_click", "double_click"}:
        x, y = args["x"], args["y"]
        w, h = size
        if (w > 1 and h > 1 and type(x) is int and type(y) is int
                and 0 <= x < w and 0 <= y < h and args.get("button", "left") == "left"):
            return f"{cmd.verb.upper()} {round(x * 1000 / (w - 1))} {round(y * 1000 / (h - 1))}"
    elif cmd.verb == "type":
        value = args["text"]
        if value and value.isprintable() and len(value) <= 512:
            return "TYPE " + value
    elif cmd.verb in {"press", "hotkey"}:
        keys = tuple(k.lower() for k in args["keys"])
        if keys in {("enter",), ("escape",), ("tab",), ("backspace",)}:
            return "PRESS " + keys[0]
        if keys in {("cmd", "a"), ("cmd", "f"), ("shift", "tab")}:
            return "HOTKEY " + "+".join(keys)
    return None


async def post_text(window, value, active, dispatch, focused):
    """Keep the window dispatcher's PID check and Unicode event budget per key pair."""
    from skydive_agent.actions.unicode_input import unicode_chunks

    if not value or not value.isprintable() or len(value) > 512:
        return "invalid_window_text"
    chunks = unicode_chunks(value)
    initial = await asyncio.to_thread(focused)
    for index, (chunk, _) in enumerate(chunks):
        if index:
            await asyncio.sleep(.016)
            if await asyncio.to_thread(focused) != initial:
                return "input_focus_changed"
        if not active() or initial[0] != window.pid:
            return "stale_or_cancelled"
        result = await dispatch(window, "TYPE " + chunk, background=False)
        if result != "input_posted":
            return result
    return "input_posted"


class WindowVideo:
    """One source for the main model and optional change evidence."""

    def __init__(self, window, log, *, observe):
        self.window = window
        self.log = log
        self.observe_changes = observe
        self.latest = None
        self.sources = OrderedDict()
        self.tick = asyncio.Event()
        self.new_goal()

    def new_goal(self):
        self.attachments = Attachments()
        self.basis = None
        self.pending = None
        self.floor = 0
        self.sources.clear()
        self.gate = ChangeGate(difference, self.log) if self.observe_changes else None

    def push(self, view):
        if view.window != self.window or not view.callback_ns:
            raise RuntimeError("Unexpected video source")
        previous = self.latest
        if previous is not None and (
            view.frame <= previous.frame or view.callback_ns < previous.callback_ns
            or view.pixels.size != previous.pixels.size
        ):
            raise RuntimeError("Window stream changed")
        if view.discontinuity:
            self.floor = view.frame
            if self.gate:
                self.gate.reset()
        self.latest = view
        if self.gate:
            self.sources[view.frame] = view
            if len(self.sources) > 16:
                self.sources.popitem(last=False)
        self.tick.set()

    def observe(self, event):
        if not self.gate:
            return
        metrics = event.metrics
        source = self.sources.pop(event.frame, None)
        if (not source or event.frame < self.floor or event.generation != 1 or event.window != self.window
                or source.callback_ns != metrics.get("callback_ns")
                or metrics.get("reset") or metrics.get("dropped") or not metrics.get("complete")):
            self.gate.reset()
        elif metrics.get("page_refresh"):
            arrival = time.monotonic_ns()
            self.gate.receive(Change(source, arrival, metrics["commit"]), self.latest, arrival)

    def current(self):
        latest = self.latest
        if latest is None or not 0 <= time.monotonic_ns() - latest.callback_ns <= 1_500_000_000:
            raise RuntimeError("Window video unavailable or stale")
        return latest

    def permits(self, basis):
        current = self.current()
        return (basis is not None and basis is self.basis and basis.frame >= self.floor
                and current.window == basis.window
                and not (self.gate and self.pending and self.gate.veto(self.pending, current, time.monotonic_ns())))

    async def after(self, ns):
        async with asyncio.timeout(1.5):
            while self.latest is None or self.latest.callback_ns <= ns:
                self.tick.clear()
                await self.tick.wait()
        return self.current()

    def frame(self, seq=0):
        attachments = self.attachments
        view = self.current()
        stamp = time.time() - (time.monotonic_ns() - view.callback_ns) / 1e9
        buf = io.BytesIO()
        view.pixels.save(buf, format="JPEG", quality=75)
        frame = ScreenFrame(buf.getvalue(), *view.pixels.size, seq=seq, ts=stamp)
        attachments.offered(frame, view)
        return frame

    async def fresh(self, seq):
        await self.after(time.monotonic_ns())
        return self.frame(seq)

    def begin(self, number, parts, fast):
        self.current()
        url = next((p["url"] for p in reversed(parts) if p["type"] == "image"), None)
        self.basis, origin = self.attachments.match(url) if url else (None, "missing")
        self.log("visual_request", number=number, fast=fast, origin=origin,
                 frame=self.basis.frame if self.basis else None)
        if self.gate:
            return self.gate.begin(number, self.basis, time.monotonic_ns(), fast)


class VisualTerra:
    """Direct DualModeLLM adapter with a bounded number of visual turns."""

    def __init__(self, video, limit):
        self.video = video
        self.limit = limit
        self.client = VisionClient(BINARY, MODEL)
        self.calls = 0
        self.last_usage = {}
        self.last_ttft_ms = None
        self.review = None

    async def _generate(self, messages, fast):
        if self.calls >= self.limit:
            raise RuntimeError("Visual request limit")
        system, parts = flatten(messages)
        self.calls += 1
        self.last_usage, self.last_ttft_ms = {}, None
        start = time.monotonic()
        hint = self.video.begin(self.calls, parts, fast)
        basis = self.video.basis
        if basis is None:
            raise RuntimeError("Cannot attribute this request to a live window frame")

        def record(event, **data):
            if event == "first_visible":
                self.last_ttft_ms = (time.monotonic() - start) * 1000
            elif event == "terra_output":
                self.last_usage = data.get("usage") or {}
            elif event == "transport_notice":
                self.video.log(event, category=data.get("category"))

        async with aclosing(self.client.generate(system, parts, record, note=hint)) as stream:
            async for delta in stream:
                yield delta
        if not fast:
            self.review = basis

    def stream_fast_action(self, messages):
        return self._generate(messages, True)

    async def reflect_low_thinking(self, messages):
        start = time.monotonic()
        answer = "".join([delta async for delta in self._generate(messages, False)])
        return LLMCallResult(answer, elapsed_ms=(time.monotonic() - start) * 1000,
                             ttft_ms=self.last_ttft_ms, usage=self.last_usage)

    async def aclose(self):
        await self.client.close()


class WindowTask:
    """A new task has no earlier user's goal, attachment, prompt, or CLI thread."""

    def __init__(self, video, limit, *, execute, post, one_click=False):
        self.video = video
        self.video.new_goal()
        self.main = VisualTerra(video, limit)
        self.post = post
        self.execute = execute
        self.one_click = one_click
        self.proposal = None
        self.posted_ns = 0
        self.before = None
        self.sent_request = None

    async def perform(self, cmd, frame):
        if cmd.verb in {"say", "noop", "done", "escalate", "clear"}:
            return ActionResult(cmd, ok=True)
        if self.main.calls == self.sent_request:
            return ActionResult(cmd, ok=False, error="Recheck the result before another input.")
        self.sent_request = self.main.calls
        if not self.execute:
            self.proposal = cmd
            raise RuntimeError("Read-only preview")
        if self.main.calls >= self.main.limit:
            raise RuntimeError("No remaining request to verify input")
        if self.one_click and (self.posted_ns or cmd.verb != "click"):
            raise RuntimeError("One click only")
        video = self.video
        basis = video.basis
        current = video.current()
        if (basis is None or basis.window != current.window or basis.frame < video.floor
                or frame is None or (frame.width, frame.height) != basis.pixels.size
                or basis.callback_ns <= self.posted_ns):
            return ActionResult(cmd, ok=False, error="Missing or outdated window image.")
        command = window_command(cmd, current.pixels.size)
        if not command:
            return ActionResult(cmd, ok=False, error="Unsupported input in this window.")
        if video.gate and video.gate.veto(cmd, current, time.monotonic_ns()):
            return ActionResult(cmd, ok=False, error="Window changed. Recheck the latest image.")
        start = time.monotonic_ns()
        video.pending = cmd
        try:
            result = await self.post(basis, command)
        finally:
            video.pending = None
        if result != "input_posted":
            raise RuntimeError("Input refused by window guard")
        self.posted_ns = time.monotonic_ns()
        self.before = current
        receipt = ActionResult(cmd, ok=True, elapsed_ms=(self.posted_ns - start) / 1e6)
        video.attachments.action(receipt)
        after = await video.after(self.posted_ns)
        self.video.log("visual_receipt", verb=cmd.verb, before=current.frame, after=after.frame,
                       changed=after.pixels != current.pixels)
        return receipt

    async def run(self, goal):
        cfg = AppConfig()
        cfg.llm.model = MODEL
        cfg.agent.device_target = "macos"
        cfg.agent.dry_run = cfg.agent.auto_capture_screen = cfg.agent.allow_slow_bash = False
        cfg.agent.reflect_mode = "always"
        cfg.agent.batch_actions_max = 2  # No batch guard, so the runtime limits each turn to one input.
        cfg.agent.max_steps_per_task = min(self.main.limit, cfg.agent.max_steps_per_task)
        cfg.context.prefill_on_rollover = cfg.context.restore_recent_memory = False
        cfg.context.persistent_desktop_memory = False
        cfg.vad.backend = "energy"  # Voice is handled separately by the Swift session.
        initial = await self.video.after(time.monotonic_ns())
        cfg.agent.watch_max_edge = max(initial.pixels.size)
        runtime = SkyDiveRuntime(
            cfg, llm=self.main, history=HistoryStore(memory_only=True),
            executor=CallbackExecutor(self.perform), frame_provider=self.video.frame,
            fresh_frame_provider=self.video.fresh, latest_video_frame=self.video.frame,
        )
        runtime.memory.system_prompt += (
            "\nYou see only one selected window. Do not leave it or interact with permissions. "
            "Available GUI inputs are click, double_click, right_click, type (up to 512 printable characters), "
            "press ENTER, ESCAPE, TAB or BACKSPACE, and hotkey CMD+A, CMD+F or SHIFT+TAB. "
            "One input per turn. Report blockers honestly. History is temporary and in memory."
        )
        try:
            result = await runtime.submit_text(goal, wait=True)
            if self.proposal is not None:
                return "proposed", "Read only · " + self.proposal.verb
            review = self.main.review
            if (result["status"] == "completed" and self.posted_ns and review is not None
                    and review.callback_ns > self.posted_ns and review.frame >= self.video.floor
                    and review.pixels != self.before.pixels):
                self.video.current()
                return "confirmed", "Reviewed the result in subsequent window video."
            return "unavailable", "No verified window result."
        finally:
            try:
                await runtime.aclose()
            finally:
                await self.main.aclose()
