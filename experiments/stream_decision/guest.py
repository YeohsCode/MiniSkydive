"""Run one single-host video experiment on one fresh macOS MacArena clone."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
from contextlib import AsyncExitStack
from pathlib import Path

import skydive_agent
from bench import Journal, LiveVideo, ROOT, ready
from machine import guest
from scenarios import guest_command, prepare, read_result
from skydive_agent.actions.parser import parse_action_line
from storage import PROJECT, sha, verify
from trial import now

from stream_decision import fc55
from stream_decision.controls import Controller, LOCAL_SYSTEM, FC_SYSTEM
from stream_decision.engine import local_model, MODEL
from stream_decision.isolation import verify_guest, Witness
from stream_decision.stream import VideoState


HERE = Path(__file__).resolve().parent
PROBE = dict(id="temporal", app="Safari", ready="Card viewer",
             instruction="Enter only the three-digit code that was on the earlier amber card into the "
                         "focused field. Leave it visible. Do not submit.")


class GuestVideo(LiveVideo):
    async def execute(self, cmd, frame):
        host = Witness()
        try:
            return await super().execute(cmd, frame)
        finally:
            self.log("host_during_action", verb=cmd.verb, **host.report())

    @staticmethod
    def command_script(cmd, size, *, native=False):
        source = LiveVideo.command_script(cmd, size, native=native)
        return "import sys\nif result.get('modal') is not False: sys.exit(77)\n" + source


async def board(env, seed, log):
    amber, blue = random.Random(seed).sample(range(100, 1000), 2)
    log("board", amber=amber, blue=blue)
    html = f"""<!doctype html><title>Card viewer</title>
    <style>body{{font: bold 72px system-ui;text-align:center;padding-top:8vh}}
    input{{font:64px system-ui;text-align:center;width:7em}}section{{margin:30px;padding:24px}}
    </style><main>Card viewer</main><section>Press Space to begin</section>
    <script>const card=document.querySelector('section');
    document.onkeydown=e=>{{if(e.code!='Space')return; e.preventDefault();document.onkeydown=null;
      card.style.background='#ffbd35';card.textContent='Amber {amber}';
      setTimeout(()=>{{card.style.background='#9cd2ff';card.textContent='Blue {blue}';
      const field=document.createElement('input');field.autocomplete='off';
      document.body.appendChild(field);field.focus();}},3400);}};</script>"""
    await guest_command(env, f"""
import pathlib,subprocess
p=pathlib.Path.home()/'card.html'
with p.open('x') as f:f.write({html!r})
subprocess.run(['open','-a','Safari',str(p)],check=True)
""")


async def phases(video):
    await asyncio.sleep(1.25)
    result = await video.execute(parse_action_line("press space"), video.frame(0))
    if not result.ok:
        raise RuntimeError("Card viewer failed to start")
    await asyncio.sleep(.9)
    video.log.keep("amber", await video.after(now()))
    await asyncio.sleep(4.5)
    video.log.keep("blue", await video.after(now()))


async def local_drive(state, task, dispatch):
    text = "User task. " + await task
    # The instruction remains available if a gap or capacity rollover forces
    # the model to start a new context. Old frames and actions are never replayed.
    state.system += "\n" + text
    while True:
        answer = await state.ask(text, limit=160)
        text, stop = await dispatch(answer.strip(), state.basis)
        if stop:
            return stop


async def session_task(video, case, args):
    log = video.log
    async with AsyncExitStack() as cleanup:
        if args.arm == "S35":
            model = await cleanup.enter_async_context(local_model(args.model_dir))
            log("engine", model=MODEL, startup=model.startup, capacity=model.capacity)
            state = VideoState(model, LOCAL_SYSTEM, width=args.width, mode=args.mode, log=log)
            await state.start()
        else:
            ws = await cleanup.enter_async_context(fc55.session(
                FC_SYSTEM, log, approved=args.modelbest, interface=args.interface, ipv4=args.ipv4))
            state = None
        dispatch = Controller(video, case, state)
        video.observer = dispatch
        task = asyncio.get_running_loop().create_future()
        start = None
        status = "incomplete"
        try:
            async with asyncio.TaskGroup() as group:
                writer = group.create_task(state.run()) if state else None
                job = group.create_task(local_drive(state, task, dispatch) if state
                                        else fc55.drive(ws, video, task, dispatch))
                try:
                    await video.after(now())
                    if case["id"] == "temporal":
                        await phases(video)
                    elif state:
                        await asyncio.wait_for(state.barrier(), 15)
                    first = await video.after(now())
                    log.keep("first", first)
                    dispatch.armed = True
                    start = now()
                    log("begin", frame=first.frame)
                    task.set_result(case["instruction"])
                    try:
                        status = await asyncio.wait_for(job, 60)
                    except TimeoutError:
                        status = "time_limit"
                finally:
                    job.cancel()
                    video.observer = None
                    if writer:
                        writer.cancel()
        except ExceptionGroup as errors:
            def report(error):
                if isinstance(error, BaseExceptionGroup):
                    for child in error.exceptions:
                        report(child)
                else:
                    log("failure", kind=type(error).__name__,
                        reason=str(error)[:160] if type(error) in (ValueError, RuntimeError) else "")
            report(errors)
            status = "failed"
        finally:
            log("end", status=status, seconds=(now()-start)/1e9 if start else None, steps=dispatch.steps)
            if state:
                log("local_stats", **state.stats())


async def episode(env, pid, window, case, args, log):
    video = GuestVideo(env, pid, window, log, "local")
    video.env.required_bundle = {"Safari": "com.apple.Safari", "TextEdit": "com.apple.TextEdit"}[case["app"]]
    async with asyncio.TaskGroup() as group:
        source = group.create_task(video.live())
        await video.after(now())
        if case["id"] == "temporal":
            await board(env, args.seed, log)
        else:
            await prepare(env, case)
        await ready(video, env, case)
        await session_task(video, case, args)
        await asyncio.sleep(.8)
        final = await video.after(now())
        log.keep("final", final)
        log("state", **await read_result(env, case))
        source.cancel()
    await asyncio.to_thread(log.read_views)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("arm", choices=("M55", "S35"))
    parser.add_argument("task")
    parser.add_argument("--seed", type=int, default=90313)
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--width", type=int, default=800)
    parser.add_argument("--mode", choices=("delta", "full"), default="full")
    parser.add_argument("--modelbest", action="store_true", help="Allow paid guest video upload to ModelBest")
    parser.add_argument("--interface")
    parser.add_argument("--ipv4")
    args = parser.parse_args()
    if not args.label.isalnum() or not Path(skydive_agent.__file__).resolve().is_relative_to(PROJECT/"src"):
        parser.error("Use a fresh label and development Python path")
    if (args.arm == "M55") != args.modelbest or (args.arm == "S35") != bool(args.model_dir):
        parser.error("Use --modelbest only for M55 and --model-dir only for S35")
    os.umask(0o077)
    verify()
    case = PROBE
    if args.task != PROBE["id"]:
        cases = json.loads((HERE/"tasks.json").read_text())
        case, = [s for s in cases if s["id"] == args.task and not s.get("holdout")]
    folder = ROOT / args.label / (args.arm+"-"+case["id"])
    folder.mkdir(parents=True, exist_ok=False)
    with (folder/"events.jsonl").open("x", buffering=1) as out:
        log = Journal(out)
        log("plan", arm=args.arm, case=case["id"], sources={p.name: sha(p) for p in sorted(HERE.iterdir())
            if p.suffix in (".py", ".cpp", ".json", ".md")}, mode=args.mode if args.arm == "S35" else "fc")
        host = Witness()
        try:
            with guest(folder) as parts:
                host.check()
                log("input_check", **parts[0].controller.verify_input())
                verify_guest(parts[0], log)
                host.check()
                asyncio.run(episode(*parts, case, args, log))
                host.check()
        finally:
            log("host", **host.report())


if __name__ == "__main__":
    main()
