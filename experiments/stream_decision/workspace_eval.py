"""One frozen task on a newly booted, invisible private Mac."""

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import time

from machine import guest
from scenarios import inspect, ocr, read_result
from storage import PROJECT, sha, verify
from skydive_desk.device import BROWSER, CALCULATOR, EDITOR, Device
from skydive_desk.decision import operate
from skydive_desk.session import failures
from skydive_desk.weights import LocalWeights
from stream_decision.engine import local_model
from stream_decision.stream import VideoState
from stream_decision.isolation import verify_guest, Witness
from stream_decision.web_run import network


HERE = Path(__file__).resolve().parent
ROOT = PROJECT / "runs/stream-decision/trials"
MANIFEST = HERE / "syntax.sha256"
CASES = json.loads((HERE / "syntax_tasks.json").read_text())


async def previous_task(device, args, log):
    """Same unscored live read before launching the test app. No test data yet."""
    if args.arm == "R35":
        device.weights = LocalWeights(args.model_dir)
    session = device.weights.session() if device.weights else local_model(args.model_dir)
    async with session as worker:
        state = VideoState(worker, "Describe a computer screen in one word.", width=800)
        await state.start()
        device.observer = state
        async with asyncio.TaskGroup() as group:
            writer = group.create_task(state.run())
            try:
                await device.after(time.monotonic_ns() + 500_000_000)
                await state.ask("Which operating system is visible?", limit=64)
                if state.writes < 1 or not worker.used or not worker.pos:
                    raise RuntimeError("No prior video")
            finally:
                device.observer = None
                writer.cancel()
    if device.weights:
        if worker.closed or worker.pos or worker.used:
            raise RuntimeError("Prior context was not cleared")
    elif worker.proc.returncode is None:
        raise RuntimeError("Cold process not released")
    log("prior", startup=worker.startup, writes=state.writes, retained=bool(device.weights))


def read_frame(view):
    pixels = view.pixels
    other = replace(view, pixels=pixels.resize((pixels.width * 2, pixels.height * 2)))
    return dict(
        frame=view.frame,
        callback=view.callback_ns,
        sha256=hashlib.sha256(pixels.tobytes()).hexdigest(),
        lines=[ocr(view), ocr(other)],
    )


async def run(parts, args, case, log):
    bundle = case["bundle"]
    receipts = []

    def record(event, **fields):
        if event == "receipt" and bundle == CALCULATOR:
            receipts.append(device.current())
        if event == "proposal":
            # Store only the command name, except the public calculator exercise.
            text = fields.get("action")
            fields["action"] = text.split()[0] if text and text.strip() else None
            if bundle == CALCULATOR and fields["action"] in ("press", "hotkey", "click"):
                fields["input"] = text[:56]
        log(event, **fields)

    device = Device(*parts, record)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(device.live())
        try:
            await device.after(0)
            if args.arm in ("C35", "R35"):
                await previous_task(device, args, log)
            await device.launch(
                bundle, base64.b64encode(case["initial"].encode()).decode() if bundle == EDITOR else None
            )
            first = await device.after(time.monotonic_ns() + 1_000_000_000)
            app = await inspect(device.env)
            if app.get("bundle") != bundle or app.get("modal") is not False:
                raise RuntimeError("Wrong application before submission")
            if bundle == EDITOR and (
                await device.saved(device.generation) is not True
                or base64.b64decode(await device.export()).decode() != case["initial"]
            ):
                raise RuntimeError("Wrong initial document")
            log("initial", **await asyncio.to_thread(read_frame, first), app=app["app"])
            current = device.current()
            log("begin", frame=current.frame)
            try:
                status = await operate(device, case["instruction"], device.generation, args)
            except Exception as exc:
                status = "error"
                log("failure", kinds=list(failures(exc)))
            log("end", status=status)
            last = await device.after(time.monotonic_ns() + 650_000_000)
            proof = await asyncio.to_thread(read_frame, last)
            actual = await read_result(device.env, {"app": "Calculator" if bundle == CALCULATOR else ""})
            if bundle == EDITOR:
                actual["saved"] = await device.saved(device.generation)
                actual["disk"] = base64.b64decode(await device.export()).decode("utf-8-sig")
            log("final", **proof, state=actual)
            for view in receipts:
                log("progress", **await asyncio.to_thread(read_frame, view))
        finally:
            stream.cancel()
            if device.weights:
                await device.weights.close()


def run_one(args, case):
    verify()
    subprocess.run(
        ["shasum", "-a", "256", "-c", MANIFEST], check=True, cwd=PROJECT, stdout=subprocess.DEVNULL
    )
    path = ROOT / (case["id"] + "-" + args.arm)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for prior in path.glob("*.jsonl"):
        if any(json.loads(s)["event"] == "begin" for s in prior.read_text().splitlines()):
            raise RuntimeError("A task was already submitted in this cell")
    witness = Witness()
    with (path / (str(time.time_ns()) + ".jsonl")).open("x", buffering=1) as file:

        def log(event, **data):
            print(
                json.dumps(dict(ns=time.monotonic_ns(), event=event, **data), ensure_ascii=False), file=file
            )
            if event in {"begin", "end", "dispatch", "failure", "abort"}:
                print(event, data, flush=True)

        log("plan", case=case["id"], arm=args.arm, manifest=sha(MANIFEST))
        try:
            with tempfile.TemporaryDirectory(dir=path) as tmp:
                folder = Path(tmp)
                with guest(folder, private_desktop=True) as parts:
                    verify_guest(parts[0], log)

                    async def episode():
                        async with contextlib.AsyncExitStack() as stack:
                            if case["bundle"] == BROWSER:
                                await stack.enter_async_context(
                                    network(parts[0], folder, args.web_interface, args.web_ipv4)
                                )
                                log("network", scope="guest", origin="www.sqlite.org", certificate="browser")
                            await run(parts, args, case, log)

                    asyncio.run(episode())
        except Exception as exc:
            log("abort", kinds=list(failures(exc)))
            raise
        finally:
            log("host", **witness.report())


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("task", choices=[t["id"] for t in CASES])
    p.add_argument("arm", choices=("M55", "S35", "C35", "R35", "G35"))
    p.add_argument("--model-dir", type=Path)
    p.add_argument("--modelbest", action="store_true")
    p.add_argument("--interface")
    p.add_argument("--ipv4")
    p.add_argument("--web-interface")
    p.add_argument("--web-ipv4")
    args = p.parse_args()
    args.constrain_editor = args.arm == "G35"
    (case,) = [q for q in CASES if q["id"] == args.task]
    if args.arm not in case["arms"]:
        p.error("Host not in this task's frozen order")
    if (args.arm == "M55") != args.modelbest or (args.arm != "M55") != bool(args.model_dir):
        p.error("Select one model explicitly")
    if case["bundle"] == BROWSER and not (args.web_interface and args.web_ipv4):
        p.error("Both web runs require the same guest-only HTTPS route")
    os.umask(0o077)
    run_one(args, case)
