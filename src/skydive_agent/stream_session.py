"""MiniSkydive macOS window sessions with optional continuous local observation."""

import argparse
import asyncio
import base64
import json
import os
import time
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

from helljumper.contracts import SessionConfig, UserCommand
from helljumper.harness.control import Snapshot
from helljumper.harness.decision import Config, Planner
from helljumper.harness.local_voice import BLOCK, LocalVoice
from helljumper.harness.stream_control import StreamControl
from helljumper.models.weights import MANIFEST, MINICPM
from helljumper.platforms.macos.capture import capture
from helljumper.platforms.macos.desktop import window_by_id
from helljumper.platforms.macos.input import dispatch
from helljumper.platforms.macos.visibility import visibility
from helljumper.streaming.backend import Backend
from helljumper.streaming.live import live_samples
from helljumper.streaming.scheduler import ChunkScheduler
from skydive_agent.press_to_talk import released_audio

OBSERVER = "efficientstream-mlx"
ANCHOR = (
    "Observe the visible interface and its changes. Read actual input values, "
    "open menus and modal text. Never infer values from a requested destination or task goal."
)


def log(event, **fields):
    print(
        json.dumps(
            {"event": event, "ns": time.monotonic_ns(), **fields}, ensure_ascii=False
        ),
        flush=True,
    )


def terra_controller(observer, record, args):
    """Only this planner adapter relies on the state-only Codex stdio protocol."""
    planner = Planner(Config(model="gpt-6.1-terra", max_calls=args.max_calls))
    planner.session.on_turn_started = record
    return StreamControl(planner, "", record, observer, start_only=args.plan_only)


async def pcm_blocks(queue):
    buffer = bytearray()
    while True:
        data = await queue.get()
        if len(data) % 2 or len(data) > 65536:
            raise ValueError("Invalid mono PCM16 length")
        buffer.extend(data)
        while len(buffer) >= 2 * BLOCK:
            yield bytes(buffer[: 2 * BLOCK])
            del buffer[: 2 * BLOCK]


class StreamSession:
    def __init__(self, args, ui, replay=None):
        if replay and (args.execute or not args.once or not args.plan_only):
            raise ValueError("Audio replay requires a single read-only plan")
        self.replay = replay
        self.turn_started = asyncio.Event()
        self.args, self.ui = args, ui
        self.window = window_by_id(args.window)
        self.visual = bool(getattr(args, "visual_terra", False))
        self.observer = None if args.observer == "none" else Backend(
            args.observer, bits=4, compact=args.observer == OBSERVER, bridge_ms=1500
        )
        self.finished = asyncio.Event()
        self.connected = False
        self.task = self.voice = None
        self.audio = None
        self.goal = ""
        self.task_id = 0
        self.speech_id = None
        self.last_callback = 0
        self.last_complete = 0
        self.last_pixels = None
        self.last_change = 0
        self.posted = 0
        self.outcome = None
        # 双工流实时调试追踪与性能日志留存开关（可通过环境变量或客户端开关实时切换）
        self.debug_trace_enabled = (
            os.environ.get("SKYDIVE_DEBUG_TRACE_WINDOW", "").lower() in {"1", "true", "yes", "on"}
            or bool(getattr(args, "debug_trace", False))
        )
        self.debug_trace_path = Path("runs") / f"duplex_trace_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"
        self._plan_started_ns: int | None = None

    def trace(self, kind, label, status, duration_ms=None, detail=""):
        """在调试开关开启时向客户端推送实时追踪项，并追加写入 duplex_trace_*.jsonl。"""
        if not self.debug_trace_enabled:
            return
        rec = {
            "ts": time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}",
            "mono_ns": time.monotonic_ns(),
            "kind": kind,
            "label": label,
            "status": status,
            "duration_ms": round(float(duration_ms), 2) if duration_ms is not None else None,
            "detail": detail,
            "log_path": str(self.debug_trace_path),
        }
        try:
            self.debug_trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.debug_trace_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
        self.send("debug.trace", **rec)

    def send(self, kind, /, **data):
        message = {"type": kind, "data": data}
        self.ui.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")

    def phase(self, label, detail):
        self.send("computer.label.updated", label=label, detail=detail)

    def record(self, row):
        event = row["event"]
        if event == "turn_started":
            self.turn_started.set()
        if event == "state_plan":
            step = row["steps"][0]
            self.summary = (
                step["kind"]
                + " "
                + (step["target"] or (step["text"] if step["kind"] != "TYPE" else ""))
            )
            dt = (time.monotonic_ns() - self._plan_started_ns) / 1e6 if self._plan_started_ns else None
            self.trace("predict", self.summary, "ready", duration_ms=dt, detail="规划完成")
        elif event == "plan_requested":
            self.phase("thinking", "Planning")
            self._plan_started_ns = time.monotonic_ns()
            self.trace("predict", "规划/预测下一步", "running", detail="请求规划器")
        elif event == "plan_interrupted":
            self.phase("working", "Updating")
            dt = (time.monotonic_ns() - self._plan_started_ns) / 1e6 if self._plan_started_ns else None
            self.trace("predict", "规划/预测被画面变化打断", "cancelled", duration_ms=dt, detail="刷新重试")
        fields = {
            k: v for k, v in row.items() if k not in {"event", "transport", "raw"}
        }
        if not self.args.record_model_text:
            for k in (
                "question",
                "answer",
                "condition",
                "target",
                "evidence",
                "steps",
                "confirmation",
                "reason",
            ):
                fields.pop(k, None)
        log(
            event, task=self.task_id, **{k: v for k, v in fields.items() if k != "task"}
        )

    async def frames(self):
        schedule = ChunkScheduler(4, 500)
        source = capture(4, self.window.number, region=self.args.region, max_width=1280)
        async with aclosing(live_samples(source, lambda: schedule, require_boundary=self.visual)) as samples:
            async for frame, selected, chunks in samples:
                if frame is not None and not frame.idle:
                    self.last_complete = frame.callback_ns
                    if self.last_pixels is None or self.last_pixels != frame.pixels:
                        self.last_change = frame.callback_ns
                        self.last_pixels = frame.pixels
                if selected:
                    if (
                        frame.window != self.window.number
                        or window_by_id(frame.window) != self.window
                    ):
                        raise ValueError(
                            "Selected window closed, moved or changed owner"
                        )
                    fraction, front = visibility(self.window)
                    log(
                        "source",
                        frame=frame.frame,
                        pts_ms=frame.pts_ms,
                        covered=fraction,
                        front=front,
                        idle=frame.idle,
                        complete_ns=self.last_complete,
                        change_ns=self.last_change,
                    )
                    if fraction >= 1:
                        raise ValueError(
                            "Window fully covered. Video updates unverified."
                        )
                    self.last_callback = frame.callback_ns
                    if self.visual:
                        self.control.push(frame)
                    else:
                        self.control.update(Snapshot(frame.frame, frame.pts_ms, frame.pixels,
                                                     changed_ns=self.last_change))
                if self.observer:
                    for chunk in chunks:
                        await self.observer.append(chunk)

    async def updates(self):
        async for e in self.observer.events():
            self.control.observe(e)
            m = e.metrics
            log(
                "video",
                frame=e.frame,
                pts_ms=e.pts_ms,
                generation=e.generation,
                commit=m.get("commit"),
                frames=m.get("frames"),
                reset=m.get("reset"),
                refresh=m.get("page_refresh"),
                update_ms=m.get("update_ms"),
                visual_frame=m.get("visual_frame", e.frame),
                reused=m.get("reused_frames"),
                encoded=m.get("encoded_frames"),
                dropped=m.get("dropped", 0),
            )
        raise RuntimeError("Video observer stopped")

    def update_task(self, state):
        self.send(
            "task.updated", task_id=str(self.task_id), state=state, title=self.goal
        )

    async def cancel(self):
        task = self.task
        if task and not task.done():
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # Voice onset and a new typed command can await the same cancellation.
            if self.task is not task:
                return
            self.update_task("cancelled")
            log("cancelled", task=self.task_id)
        self.task = None

    async def submit(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("Expected a nonempty task up to 4000 characters")
        await self.cancel()
        if self.finished.is_set():
            return
        self.task_id += 1
        self.goal = text.strip()
        self.summary = ""
        if not self.visual:
            self.control.begin(self.goal)
            self.control.calls = 0
        self.update_task("active")
        self.phase("working", "Observing")
        log("task_started", task=self.task_id)
        self.task = self.group.create_task(self.plan())

    async def plan(self):
        try:
            async with asyncio.timeout(self.args.seconds):
                if self.visual:
                    from skydive_live.window import WindowTask

                    trial = WindowTask(self.control, self.args.max_calls, execute=self.args.execute,
                                       one_click=self.args.one_click, post=self.post_window)
                    status, message = await trial.run(self.goal)
                else:
                    await self.control.run(self.action)
                    status, message = "unavailable", "No confirmed outcome"
        except EndTask as end:
            status, message = end.args
        except TimeoutError:
            log("task_timeout", task=self.task_id)
            status, message = "unavailable", "Task timed out"
        except (ValueError, OSError, RuntimeError, LookupError) as exc:
            status, message = "unavailable", str(exc)
            log("task_error", error=type(exc).__name__)
        self.update_task(status)
        self.phase("idle", "Ready")
        self.send("say", text=message)
        self.outcome = status
        log("task_result", task=self.task_id, status=status)
        if self.args.once:
            self.finished.set()

    def emit_visual_feedback(self, command):
        """零大模型 token：向客户端发送鼠标指针轨迹/点击波纹与焦点输入框高亮提示。"""
        parts = command.split()
        if not parts:
            return
        verb = parts[0].upper()
        if verb == "TYPE":
            self.send("input.highlight")
            return
        if verb in ("CLICK", "DOUBLE_CLICK", "RIGHT_CLICK", "MOVE", "DRAG"):
            nums = []
            for tok in parts[1:]:
                try:
                    nums.append(float(tok.strip(",()")))
                except ValueError:
                    continue
            wx, wy, ww, wh = self.window.bounds
            def _to_global(nx, ny):
                # stream_runtime 的输入指令使用 0..1000 归一化坐标，这里换算回全局屏幕坐标
                return (
                    wx + max(0.0, min(1000.0, nx)) * max(1.0, ww - 1.0) / 1000.0,
                    wy + max(0.0, min(1000.0, ny)) * max(1.0, wh - 1.0) / 1000.0,
                )
            if len(nums) >= 2:
                gx, gy = _to_global(nums[0], nums[1])
                self.send(
                    "cursor.event",
                    x=gx,
                    y=gy,
                    verb=verb.lower(),
                    click=verb in ("CLICK", "DOUBLE_CLICK", "RIGHT_CLICK"),
                )
            if verb == "DRAG" and len(nums) >= 4:
                gx2, gy2 = _to_global(nums[2], nums[3])
                self.send(
                    "cursor.event",
                    x=gx2,
                    y=gy2,
                    verb="drag_end",
                    click=False,
                )

    async def action(self, snapshot, command):
        if command == "STARTED":
            raise EndTask("planned", "Plan only · " + self.summary)
        if command == "DONE":
            raise EndTask("confirmed", "Confirmed from subsequent video")
        if command in (None, "UNAVAILABLE"):
            raise EndTask("unavailable", "No verified result. " + self.summary)
        verb = command.partition(" ")[0]
        if not self.args.execute:
            log("proposal", task=self.task_id, verb=verb, frame=snapshot.number)
            raise EndTask("proposed", "Read only · " + self.summary)
        if self.control.calls >= self.control.config.max_calls:
            raise EndTask("unavailable", "No remaining call to verify the action")
        if self.args.one_click and (self.posted or verb != "CLICK"):
            raise EndTask("unavailable", "Only one click is permitted")
        return await self.post_window(snapshot, command)

    async def post_window(self, snapshot, command):
        verb = command.partition(" ")[0]
        if not self.args.execute or self.args.one_click and (self.posted or verb != "CLICK"):
            return "not_permitted"
        number = snapshot.frame if self.visual else snapshot.number
        identity = self.task_id

        def active():
            return bool(identity == self.task_id and self.task and not self.task.cancelling()
                        and not self.finished.is_set() and self.ui.returncode is None
                        and not self.ui.stdout.at_eof() and number >= self.control.floor
                        and time.monotonic_ns() - self.last_callback <= 1_500_000_000)

        async def post():
            if not active():
                return "stale_or_cancelled"
            fraction, front = visibility(self.window)
            if fraction >= 1 or not front:
                return "obscured_or_background"
            if self.visual:
                from skydive_live.window import ordinary_window

                if not await asyncio.to_thread(ordinary_window, self.window.pid):
                    return "unconfirmed_focus"
                if not active() or not self.control.permits(snapshot):
                    return "stale_visual_basis"
            self.emit_visual_feedback(command)
            t_exec0 = time.monotonic_ns()
            if self.visual and verb == "TYPE":
                from skydive_agent.actions.unicode_input import _focused_element
                from skydive_live.window import post_text

                out = await post_text(self.window, command.partition(" ")[2], active, dispatch, _focused_element)
            else:
                out = await dispatch(self.window, command, background=False)
            self.trace(
                "exec",
                command if self.args.record_model_text else verb,
                "ok" if out == "input_posted" else out,
                duration_ms=(time.monotonic_ns() - t_exec0) / 1e6,
                detail=f"frame={number}",
            )
            return out

        # Do not strand the mouse button or a key between down and up on stop.
        posting = asyncio.create_task(post())
        try:
            result = await asyncio.shield(posting)
        except asyncio.CancelledError:
            log("interrupted_action", status=await posting, verified=False)
            raise
        if result == "input_posted":
            self.posted += 1
        log("receipt", task=identity, verb=verb, status=result)
        return result

    async def on_voice(self, kind, text):
        log(
            "voice",
            kind=kind,
            characters=len(text),
            **({"text": text} if self.args.record_model_text else {}),
        )
        if kind == "interrupt":
            if self.task is None or self.task.done():
                self.goal = ""
            self.speech_id = self.task_id
            self.send("live.activity", active=True)
            await self.cancel()
            if self.speech_id == self.task_id:
                self.phase("listening", "Listening")
            return
        if self.speech_id is None or self.task_id != self.speech_id:
            return
        self.send("live.transcript", text=text, final=kind == "final")
        if kind == "final":
            self.speech_id = None
            self.send("live.activity", active=False)
            if text.strip(" 。.!！,，?？").casefold() in {
                "",
                "stop",
                "cancel",
                "停止",
                "取消",
                "停下",
            }:
                self.goal = ""
                self.phase("idle", "Stopped")
                if self.args.once:
                    self.finished.set()
                return
            await self.submit(
                self.goal + "\nUser correction (takes priority): " + text
                if self.goal
                else text
            )

    async def replay_voice(self):
        await self.turn_started.wait()
        await self.replay.listen(self.on_voice)

    async def decode_recording(self, samples):
        import numpy as np

        try:
            model = await asyncio.to_thread(LocalVoice, "auto")
            waveform = np.frombuffer(samples, "<i2").astype(np.float32) / 32768
            text = await asyncio.to_thread(model.decode, waveform)
        except Exception as exc:
            self.send("error", code="audio", message=str(exc))
            return
        if text.strip():
            await self.on_voice("interrupt", "")
            await self.on_voice("final", text)

    async def toggle_voice(self, enabled):
        if self.replay:
            self.send("live.state", on=False)
            return
        self.speech_id = None
        if self.voice:
            self.voice.cancel()
            await asyncio.gather(self.voice, return_exceptions=True)
            self.voice = None
            self.audio = None
        if enabled:
            model = await asyncio.to_thread(LocalVoice, "auto")
            self.audio = asyncio.Queue(maxsize=32)
            self.voice = self.group.create_task(
                model.listen(pcm_blocks(self.audio), self.on_voice)
            )
            log(
                "voice_models",
                models={k: MANIFEST[k] for k in ("silero-vad", "sensevoice-int8")},
            )
        self.send("live.state", on=enabled, provider="Silero + SenseVoice")

    async def receive(self):
        async for line in self.ui.stdout:
            packet = json.loads(line)
            kind, data = packet["type"], packet["data"]
            if not self.connected:
                if kind != "session.create":
                    raise ValueError("Missing MiniSkydive handshake")
                self.connected = True
                log("connected", client=data["client"])
                self.send(
                    "session.created",
                    provider=("MiniSkydive · visual Terra · " if self.visual else "") + self.args.observer,
                    instruction=self.args.instruction,
                )
                self.phase("idle", "Ready")
            elif kind == "input.text.append":
                if self.voice and not self.replay:
                    await self.toggle_voice(False)
                self.speech_id = None
                self.send("live.activity", active=False)
                await self.submit(data["text"])
            elif kind == "computer.input.nack":
                self.goal = ""
                self.speech_id = None
                await self.cancel()
                if self.voice or data.get("scope") == "escape":
                    await self.toggle_voice(False)
                self.phase("idle", "Stopped")
                if self.args.once:
                    self.outcome = "cancelled"
                    self.finished.set()
            elif kind == "input.audio.commit" and not self.replay:
                try:
                    samples = released_audio(data)
                except ValueError as exc:
                    self.send("error", code="audio", message=str(exc))
                    continue
                if samples:
                    if self.voice:
                        await self.toggle_voice(False)
                    self.voice = self.group.create_task(self.decode_recording(samples))
            elif kind in ("live.start", "live.stop"):
                await self.toggle_voice(kind == "live.start")
            elif kind == "debug.trace.toggle":
                self.debug_trace_enabled = bool(data.get("enabled", False))
                self.trace("exec", "调试小窗与性能日志", "enabled" if self.debug_trace_enabled else "disabled")
            elif kind == "media.pcm16":
                if self.audio is not None:
                    self.audio.put_nowait(
                        base64.b64decode(data["samples"], validate=True)
                    )
            else:
                raise ValueError("Unexpected MiniSkydive client message")
        self.finished.set()

    async def run(self):
        async with AsyncExitStack() as cleanup:
            if self.observer:
                await self.observer.start(SessionConfig("miniskydive", capacity=2))
                cleanup.push_async_callback(self.observer.close)
                await self.observer.instruct(UserCommand(1, ANCHOR))
                cleanup.push_async_callback(self.observer.cancel, 1)
            if self.visual:
                from skydive_live.window import MODEL, WindowVideo

                self.control = WindowVideo(self.window.number, log, observe=self.observer is not None)
                model = MODEL
            else:
                self.control = terra_controller(self.observer, self.record, self.args)
                cleanup.push_async_callback(self.control.planner.close)
                model = self.control.config.model
            log(
                "configuration",
                window=self.args.window,
                region=self.args.region,
                execute=self.args.execute,
                checkpoint=MANIFEST[self.args.observer] if self.observer else None,
                bits=4 if self.observer else None,
                compact=self.observer.compact if self.observer else None,
                planner=model,
                visual_terra=self.visual,
            )
            async with asyncio.TaskGroup() as group:
                self.group = group
                workers = [group.create_task(self.receive()), group.create_task(self.frames())]
                if self.observer:
                    workers.append(group.create_task(self.updates()))
                if self.replay:
                    workers.append(group.create_task(self.replay_voice()))
                if self.args.once:
                    try:
                        await asyncio.wait_for(
                            self.finished.wait(), timeout=self.args.seconds + 10
                        )
                    except TimeoutError:
                        log("session_timeout")
                        self.finished.set()
                else:
                    await self.finished.wait()
                for task in workers + [self.task, self.voice]:
                    if task and not task.done():
                        task.cancel()
        if self.args.once and self.outcome not in ("planned", "proposed", "confirmed"):
            raise SystemExit(2)


class EndTask(Exception):
    """Stop the current batch without closing the video stream."""


async def main(args, replay=None):
    if args.execute:
        raise SystemExit("个人窗口只读。请运行 ./start_app.sh --desk，在独立桌面执行任务。")
    window_by_id(args.window)
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "TMPDIR", "USER", "LANG", "__CF_USER_TEXT_ENCODING")
        if k in os.environ
    }
    env.update(
        MINISKYDIVE_WINDOW=str(args.window),
        MINISKYDIVE_VISUAL_TERRA=str(int(args.visual_terra)),
        MINISKYDIVE_OBSERVER=args.observer,
        MINISKYDIVE_EXECUTE=str(int(args.execute)),
        MINISKYDIVE_ONCE=str(int(args.once)),
    )
    ui = await asyncio.create_subprocess_exec(
        args.client,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=1024 * 1024,
    )
    try:
        await StreamSession(args, ui, replay).run()
    finally:
        ui.stdin.close()
        try:
            await asyncio.wait_for(ui.wait(), 4)
        except TimeoutError:
            ui.terminate()
            await ui.wait()


def parse_args(argv=None):
    # Sending the window to a remote model requires the full opt-in flag.
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--window", type=int, required=True)
    parser.add_argument("--visual-terra", action="store_true",
                        help="Use MiniSkydive and send task text and selected window images to Terra")
    parser.add_argument("--observer", choices=["none", OBSERVER, MINICPM])
    parser.add_argument("--instruction")
    parser.add_argument("--debug-trace", action="store_true", help="开启双工流实时调试小窗与 JSONL 性能日志")
    parser.add_argument("--region", type=int, nargs=4, metavar=("X", "Y", "W", "H"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Disabled. Run ./start_app.sh --desk for isolated input.",
    )
    mode.add_argument(
        "--plan-only", action="store_true", help="Stop at first plan, before grounding"
    )
    parser.add_argument(
        "--one-click",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--once", action="store_true", help="Exit after the first task")
    parser.add_argument("--max-calls", type=int, default=8)
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--record-model-text", action="store_true")
    args = parser.parse_args(argv)
    if args.observer is None:
        args.observer = "none" if args.visual_terra else OBSERVER
    if args.observer == "none" and not args.visual_terra:
        parser.error("--observer none requires --visual-terra")
    if args.visual_terra and args.plan_only:
        parser.error("Use --visual-terra without --execute for a read-only preview")
    if args.one_click and not (args.once and args.execute):
        parser.error("--one-click requires --execute --once")
    if args.execute and args.region:
        parser.error("Cropped video is read-only")
    if args.once and not (args.instruction or "").strip():
        parser.error("--once requires --instruction")
    if not 2 <= args.max_calls <= 1000 or args.seconds <= 0:
        parser.error("Invalid task budget")
    return args


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
