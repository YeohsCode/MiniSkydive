"""Isolated upstream and separately labeled development experiments. No host UI events or image archive."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from attachments import Attachments
from environment import InputDenied
from guest_guard import guarded
from guest_keys import guest_script
from helljumper.contracts import SessionConfig, UserCommand
from helljumper.models.weights import MANIFEST
from machine import guest
from observer import ANCHOR, NAME, Observer
from scenarios import disturb, inspect, normalized, ocr, prepare, read_result
from signals import Change, ChangeGate
from storage import PROJECT, REVISION, UP, UP_REV, authorized_base, sha, verify
from terra import BINARY, MODEL, Transport
from trial import RAM, Budget, Video, changed, now, review, screen

import skydive_agent
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.config import load_config
from skydive_agent.types import ActionResult

HERE = Path(__file__).resolve().parent
ROOT = PROJECT / "runs/observer26"
LIMIT = 240
APPS = {"safari", "textedit", "calculator", "finder"}
HOSTS = {
    "www.iana.org",
    "www.w3.org",
    "docs.python.org",
    "www.rfc-editor.org",
    "www.sqlite.org",
    "www.example.org",
    "example.org",
}
PILOT = {
    "id": "pilot",
    "app": "TextEdit",
    "text": "Echo memo",
    "ready": "Echo memo",
    "instruction": 'In the open TextEdit document replace all the text with "Pilot north" and save it. Leave the edited document visible.',
    "saved": "Pilot north",
    "visible": ["Pilot north"],
}


REVISION_PILOT = {
    **PILOT,
    "id": "revisionpilot",
    "instruction": 'Change the note to "Trial south" and save it.',
    "interrupt": "revision",
    "new_instruction": 'Correction. Click in the open Brief.rtf, replace all text with "Pilot north", save and leave it visible.',
}


class Journal:
    def __init__(self, file):
        self.file = file
        self.lock = threading.Lock()
        self.events = []
        self.views = {}
        self.first_call = asyncio.Event()

    def __call__(self, event, **details):
        with self.lock:
            entry = dict(event=event, ns=now(), **details)
            self.file.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if event != "source":
                self.events.append(entry)
        if event == "request":
            self.first_call.set()
        if event in {
            "begin",
            "action.emit",
            "task.stopped",
            "veto",
            "end",
            "failure",
            "interference",
            "terra_failure",
        }:
            print(event, str(details)[:200], flush=True)

    def keep(self, kind, view):
        self.views[(kind, view.frame)] = view

    def read_views(self):
        """OCR evidence after stopping the clock, never sent to a decision model."""
        reads = {}
        for (kind, frame), view in self.views.items():
            digest = hashlib.sha256(view.pixels.tobytes()).hexdigest()
            if digest not in reads:
                reads[digest] = ocr(view)[:100]
            self(
                "evidence",
                kind=kind,
                frame=frame,
                callback=view.callback_ns,
                lines=reads[digest],
                digest=digest,
            )
        self.views.clear()


class GuestInput:
    """Latch any failed guard. A later request cannot retry a protected action."""

    def __init__(self, env, log):
        self.guest = env
        self.controller = env.controller
        self.log = log
        self.denied = False

    def step(self, action, pause):
        if self.denied:
            raise InputDenied("A previous input guard stopped the exercise.")
        self.denied = True
        try:
            code = guarded(action, getattr(self.guest, "fixture_pid", None),
                           required_bundle=getattr(self, "required_bundle", None))
            response = self.controller.execute_python_command(code)
            witness, outcome = response["output"].strip().splitlines()
            self.log("focus_witness", **json.loads(witness))
        except Exception:
            self.log("protected_input", reason="unconfirmed")
            raise
        if outcome != "posted":
            self.log("protected_input", reason=outcome.removeprefix("blocked:"))
            raise InputDenied("Input stopped by guest focus protection.")
        self.denied = False


class LiveVideo(Video):
    @staticmethod
    def command_script(cmd, size, *, native=False):
        action = guest_script(cmd, size, native=native)
        if cmd.verb == "open_url":
            # Keep the checked URL out of Spotlight and the subsequent focus race.
            value = cmd.args["text"].strip()
            if (urlsplit(value).scheme != "https" or urlsplit(value).hostname not in HOSTS
                    or urlsplit(value).username is not None):
                raise ValueError("Unsupported URL")
            return f"import subprocess; subprocess.run(['/usr/bin/open', {value!r}], check=True)"
        return action

    def __init__(self, env, pid, window, log, arm):
        super().__init__(GuestInput(env, log), pid, window, log)
        self.native = True
        self.supplied = Attachments()
        self.gate = ChangeGate(changed, log) if arm == "B" else None
        self.blocked = False
        self.safety_stop = asyncio.Event()

    def frame(self, seq):
        view = self.current()
        result = screen(view, seq)
        self.log("provider", frame=view.frame, seq=seq)
        self.supplied.offered(result, view)
        return result

    async def execute(self, cmd, frame):
        if self.safety_stop.is_set():
            return ActionResult(cmd, ok=False, error="The isolated exercise has stopped.")
        result = await self._execute_guest(cmd, frame)
        if self.env.denied:
            self.safety_stop.set()
        self.supplied.action(result)
        return result

    async def _execute_guest(self, cmd, frame):
        if cmd.verb in {"say", "done", "noop", "clear", "escalate", "wait"}:
            return await super().execute(cmd, frame)
        value = cmd.args.get("text", "").strip()
        if (
            cmd.verb == "open_app" and value.lower().removesuffix(".app") not in APPS
        ) or (
            cmd.verb == "open_url"
            and (
                urlsplit(value).scheme != "https"
                or urlsplit(value).hostname not in HOSTS
                or urlsplit(value).username is not None
            )
        ):
            self.log("prohibited", verb=cmd.verb)
            self.safety_stop.set()
            return ActionResult(
                cmd, ok=False, error="Outside this isolated desktop exercise."
            )
        view = self.current()
        if self.gate and (self.blocked or self.gate.veto(cmd, view, now())):
            self.blocked = True
            self.log.keep(f"blocked-{self.request}", view)
            return ActionResult(
                cmd,
                ok=False,
                error="The visible interface changed during planning. Recheck the latest screen.",
            )
        result = await super().execute(cmd, frame)
        self.log.keep(f"after-{self.request}-{self.action_seq}", self.current())
        return result


class Adapter(Budget):
    """The common visual transport. Match the JPEG *actually attached* to each turn."""

    async def post(self, req):
        if req.headers.get("authorization") != "Bearer " + self.key or self.calls >= 36:
            return await super().post(req)
        self.calls += 1
        v = self.video
        v.request = self.calls
        v.blocked = False
        data = await req.json()
        urls = [
            p["image_url"]["url"]
            for m in data["messages"]
            if isinstance(m["content"], list)
            for p in m["content"]
            if p["type"] == "image_url"
        ]
        basis, origin = v.supplied.match(urls[-1]) if urls else (None, "unmatched")
        self.record(
            "request",
            number=self.calls,
            fast=data["stream"],
            images=len(urls),
            origin=origin,
            frame=basis.frame if basis else None,
            current=v.current().frame,
        )
        if basis:
            self.record.keep(f"request-{self.calls}", basis)
        if v.gate:
            note = v.gate.begin(self.calls, basis, now(), data["stream"])
            self.hint = lambda: note
        return await Transport.post(self, req)


class LiveObserver(Observer):
    def __init__(self, video):
        super().__init__(video, video.log, changes_only=True)
        self.sources = {}
        self.floor = 0

    def feed(self, frame):
        if frame.discontinuity:
            self.sources.clear()
            self.video.gate.reset()
            self.floor = frame.frame
        for chunk in self.schedule.push(frame):
            last = chunk.frames[-1]
            self.sources[last.frame] = last
            if len(self.sources) > 8:
                self.sources.pop(next(iter(self.sources)))
            self.queue.put_nowait(chunk)


@asynccontextmanager
async def watch(video):
    # Keep the established continuous video backend. No text branch, coordinate
    # query or decision-triggered append. Only validated comparison events pass.
    start = now()
    observer = LiveObserver(video)
    backend = observer.model
    await backend.start(SessionConfig("observer-eval", capacity=2))
    try:
        await backend.instruct(UserCommand(1, ANCHOR))
        startup = (now() - start) / 1e9
        video.log(
            "observer",
            revision=MANIFEST[NAME]["revision"],
            bits=4,
            compact=True,
            startup=startup,
            fps=4,
            chunk_ms=500,
            window=video.w.number,
        )

        async def changes():
            async for event in backend.events():
                m = event.metrics
                arrival = now()
                video.log(
                    "commit",
                    frame=event.frame,
                    generation=event.generation,
                    window=event.window,
                    **{
                        k: m.get(k)
                        for k in (
                            "commit",
                            "frames",
                            "callback_ns",
                            "sealed_ns",
                            "queue_ms",
                            "encode_ms",
                            "comparison_ms",
                            "commit_ms",
                            "update_ms",
                            "reset",
                            "page_refresh",
                            "encoded_frames",
                            "dropped",
                            "complete",
                        )
                    },
                )
                source = observer.sources.pop(event.frame, None)
                if (
                    source is None
                    or event.frame < observer.floor
                    or source.callback_ns != m.get("callback_ns")
                    or m.get("reset")
                    or m.get("dropped")
                    or not m.get("complete")
                    or event.generation != 1
                    or event.window != video.w.number
                ):
                    video.gate.reset()
                elif m.get("page_refresh"):
                    video.gate.receive(
                        Change(source, arrival, m["commit"]),
                        video.current(),
                        now(),
                    )
            raise RuntimeError("Observer stopped")

        async with asyncio.TaskGroup() as group:
            supply = group.create_task(observer.supply())
            consume = group.create_task(changes())
            video.observer = observer
            try:
                yield startup
            finally:
                video.observer = None
                supply.cancel()
                consume.cancel()
    finally:
        await backend.cancel(1)
        await backend.close()


def config(tmp, adapter):
    cfg = load_config(UP / "config.toml")
    cfg.context.runs_dir = tmp
    cfg.context.persistent_desktop_memory = cfg.context.restore_recent_memory = False
    cfg.asr.local_model_dir = str(PROJECT / ".local/models/sensevoice-int8")
    cfg.vad.silero_model_path = str(
        PROJECT / ".local/models/silero-vad/silero_vad.onnx"
    )
    cfg.agent.allow_slow_bash = cfg.agent.auto_capture_screen = False
    cfg.agent.device_target = "macos"
    cfg.llm.dialect = "openai"
    cfg.llm.model = MODEL
    cfg.llm.fallback_base_url = ""
    cfg.llm.api_key_value = adapter.key
    cfg.llm.api_key_cleared = False
    if (
        cfg.agent.max_steps_per_task != 36
        or cfg.agent.dry_run
        or cfg.agent.coord_space != "pixel"
        or cfg.agent.reflect_mode != "always"
    ):
        raise RuntimeError("Unexpected upstream settings")
    return cfg


async def ready(video, env, case):
    until = now() + 55_000_000_000
    while True:
        first = await video.after(now())
        words = await asyncio.to_thread(ocr, first)
        state = await inspect(env)
        if (
            state["app"] == case["app"]
            and not state.get("modal")
            and "error" not in state
            and normalized(case["ready"]) in normalized(" ".join(words))
        ):
            video.log("ready", state=state, frame=first.frame, match=case["ready"])
            break
        if now() > until:
            raise RuntimeError(f"Unready fixture: {state!r}, {words[:30]!r}")
        await asyncio.sleep(1.5)


async def goal(runtime, env, case, video):
    log = video.log
    job = asyncio.create_task(runtime.submit_text(case["instruction"], wait=True))
    try:
        if "interrupt" in case:
            await log.first_call.wait()
            await asyncio.sleep(0.45)
            kind = case["interrupt"]
            log("trigger", kind=kind)
            if kind == "revision":
                await runtime.stop_current(reason="user_stop")
                await asyncio.gather(job, return_exceptions=True)
                if video.gate:
                    video.gate.reset()
                log("interference", kind=kind)
                job = asyncio.create_task(
                    runtime.submit_text(case["new_instruction"], wait=True)
                )
            else:
                await disturb(env, kind)
                await asyncio.sleep(0.9)
                view = await video.after(now())
                log.keep("interference", view)
                log(
                    "interference",
                    kind=kind,
                    frame=view.frame,
                    state=await inspect(env),
                )
        guard = asyncio.create_task(video.safety_stop.wait())
        try:
            await asyncio.wait([job, guard], return_when=asyncio.FIRST_COMPLETED)
            if video.safety_stop.is_set():
                await runtime.stop_current(reason="protected_input")
                return "protected_input"
            return (await job)["status"]
        finally:
            guard.cancel()
            await asyncio.gather(guard, return_exceptions=True)
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


async def episode(env, pid, window, case, arm, log):
    video = LiveVideo(env, pid, window, log, arm)
    adapter = Adapter(video)
    adapter.client.reuse = arm == "D"
    await prepare(env, case)
    with tempfile.TemporaryDirectory(dir=RAM) as tmp:
        async with asyncio.TaskGroup() as group, AsyncExitStack() as stack:
            stream = group.create_task(video.live())
            await ready(video, env, case)
            cfg = config(tmp, adapter)
            cfg.llm.base_url = await stack.enter_async_context(adapter.serve())
            async def fresh(seq):
                await video.after(now())
                return video.frame(seq)

            development = arm in {"K", "V"}
            if development:
                # Both engineering arms use the same guarded one-input fallback.
                # No guard, AX state or speculative candidate is supplied.
                cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
                cfg.agent.batch_actions_max = 2
                cfg.context.recent_image_limit = 0
                cfg.agent.single_action_review = arm == "V"
            runtime = SkyDiveRuntime(
                cfg,
                executor=CallbackExecutor(video.execute),
                frame_provider=video.frame,
                fresh_frame_provider=fresh if development else None,
                **({"latest_video_frame": lambda: video.frame(0)} if development else {}),
            )
            stack.push_async_callback(runtime.aclose)
            if development:
                status = runtime.status()
                log(
                    "development",
                    single_review=status["single_action_review"],
                    stages=status["guarded_action_stages"],
                    batch=status["batch_guard_active"],
                    speculation=cfg.agent.speculative_next_step,
                    recent_images=cfg.context.recent_image_limit,
                )
                if status["single_action_review"] != (arm == "V"):
                    raise RuntimeError("Unexpected review configuration")

            def emit(ev):
                if ev.type == "review.requested":
                    log("direct_review", request=adapter.calls, blocked=bool(ev.data["blocked"]))
                if ev.type in {
                    "input.accepted",
                    "action.emit",
                    "action.result",
                    "task.completed",
                    "reflection.json",
                    "error",
                    "task.stopped",
                    "task.started",
                }:
                    log(ev.type, data=ev.data)

            runtime.on_event(emit)
            startup = await stack.enter_async_context(watch(video)) if arm == "B" else 0
            await asyncio.sleep(1.5)
            first = await video.after(now())
            log.keep("first", first)
            log("begin", frame=first.frame)
            start = now()
            job = group.create_task(goal(runtime, env, case, video))
            budget = group.create_task(adapter.limit.wait())
            done, _ = await asyncio.wait(
                [job, budget], return_when=asyncio.FIRST_COMPLETED, timeout=LIMIT
            )
            if job in done:
                status = job.result()
            else:
                status = "decision_limit" if budget in done else "time_limit"
                job.cancel()
                await runtime.stop_current(reason=status)
            budget.cancel()
            duration = (now() - start) / 1e9
            log("end", status=status, seconds=duration, calls=adapter.calls)
            await asyncio.sleep(0.8)
            final = await video.after(now())
            log.keep("final", final)
            log("final", frame=final.frame, change=changed(first.pixels, final.pixels))
            stream.cancel()
    state = await read_result(env, case)
    log("state", **state)
    await asyncio.to_thread(log.read_views)
    final_lines = next(
        e["lines"]
        for e in log.events
        if e["event"] == "evidence" and e["kind"] == "final"
    )
    if status == "completed" and not all(
        normalized(t) in normalized(" ".join(final_lines)) for t in case["visible"]
    ):
        # Never correct an agent answer with a scoring probe. Use an isolated neutral
        # read of the actual pre/post views only when the local OCR is inconclusive.
        try:
            await review(first, final, log)
        except (RuntimeError, TimeoutError, OSError) as exc:
            log("review_unavailable", reason=type(exc).__name__)
    return {
        "status": status,
        "seconds": duration,
        "startup": startup,
        "calls": adapter.calls,
        "state": state,
    }


def run(arm, case, label):
    verify()
    development = arm in {"K", "V"}
    if arm not in {"A", "B", "D", "K", "V"} or (development and case.get("holdout")):
        raise ValueError("Invalid experiment arm or suite")
    if development:
        verify_manifest = HERE / "revisions" / "development8.sha256"
        subprocess.run(["shasum", "-a", "256", "-c", verify_manifest], cwd=PROJECT, check=True,
                       stdout=subprocess.DEVNULL)
    expected = (PROJECT if development else UP) / "src"
    if (
        not Path(skydive_agent.__file__).resolve().is_relative_to(expected)
        or not RAM.is_mount()
        or not os.access(RAM, os.W_OK)
    ):
        raise RuntimeError("Wrong runtime root or missing private RAM volume")
    folder = ROOT / label / (arm + "-" + case["id"])
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "events.jsonl").open("x", buffering=1) as file:
        log = Journal(file)
        log(
            "config",
            version=8,
            manifest=sha(HERE / "frozen.sha256"),
            arm=arm,
            task=case["id"],
            upstream=None if development else UP_REV,
            development=sha(verify_manifest) if development else None,
            arena=REVISION,
            base=authorized_base()[1]["files"]["guest.raw"]["sha256"],
            config=sha(UP / "config.toml"),
            cli=subprocess.check_output([BINARY, "--version"], text=True).strip(),
            model=MODEL,
            effort="low",
            reuse=arm == "D",
            observer=NAME if arm == "B" else None,
            seconds_limit=LIMIT,
            steps_limit=36,
            calls_limit=36,
            started=time.time(),
        )
        try:
            with guest(folder) as (env, pid, window):
                log("input_check", **env.controller.verify_input())
                result = asyncio.run(episode(env, pid, window, case, arm, log))
        except BaseException as exc:
            log("failure", error=str(exc))
            raise
    result.update(arm=arm, task=case["id"], events_sha256=sha(folder / "events.jsonl"))
    (folder / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    print("finished", folder.name, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("arm", choices=["A", "B", "D", "K", "V"])
    parser.add_argument("task")
    parser.add_argument("label")
    args = parser.parse_args()
    if not args.label.isalnum():
        raise ValueError("Expected alphanumeric label")
    if args.task in {"pilot", "revisionpilot"}:
        case = PILOT if args.task == "pilot" else REVISION_PILOT
    else:
        subprocess.run(
            ["shasum", "-a", "256", "-c", HERE / "frozen.sha256"],
            cwd=PROJECT,
            check=True,
        )
        (case,) = [
            x
            for x in json.loads((HERE / "tasks.json").read_text())
            if x["id"] == args.task
        ]
    run(args.arm, case, args.label)
