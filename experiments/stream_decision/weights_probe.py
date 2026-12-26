"""Controlled live transcription timings and model lifecycle in a private Mac."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from machine import guest
from storage import PROJECT, verify
from skydive_desk.device import EDITOR, Device
from skydive_desk.editing import Edit
from skydive_desk.weights import LocalWeights
from stream_decision.engine import local_model
from stream_decision.isolation import Witness, verify_guest
from stream_decision.readability import samples
from stream_decision.stream import VideoState


def require(condition):
    if not condition:
        raise RuntimeError("Measurement invariant failed")


async def read(device, manager, text, index, *, warm):
    events = []
    start = time.monotonic()
    async with manager as worker:
        require(worker.reused == warm and worker.used == worker.pos == 0)
        state = VideoState(
            worker,
            "Read the active macOS document from the live video.",
            width=800,
            log=lambda event, **v: events.append((event, v)),
        )
        await state.start()
        device.observer = state
        async with asyncio.TaskGroup() as group:
            writer = group.create_task(state.run())
            try:
                await device.after(time.monotonic_ns() + 500_000_000)
                answer = await state.ask(
                    "Transcribe the text inside the document, excluding all interface elements. Output only the original text.",
                    limit=96,
                )
                elapsed = time.monotonic() - start
            finally:
                device.observer = None
                writer.cancel()
        first = next(v for k, v in events if k == "prefill")
        require(first["visual"] > 0 and state.writes >= 1)
        row = dict(
            index=index,
            warm=warm,
            exact=answer.strip() == text,
            writes=state.writes,
            startup_s=round(worker.startup, 4),
            answer_s=round(elapsed, 4),
            first_write_s=round(first["engine_s"], 4),
            reference=hashlib.sha256(text.encode()).hexdigest(),
        )
    return dict(**row, release_s=round(time.monotonic() - start, 4))


async def run(parts, args, report):
    device = Device(*parts, lambda *a, **k: None)
    slot = LocalWeights(args.model_dir)
    async with asyncio.TaskGroup() as group:
        live = group.create_task(device.live())
        try:
            await device.after(0)
            await device.launch(EDITOR)
            previous = ""
            for index, _, text in samples(args.seed):
                require(
                    await device.replace_focused(Edit("field", True, previous, text), device.generation)
                    is True
                )
                previous = text
                for reuse in (bool(index % 2), not bool(index % 2)):
                    if reuse:
                        # Prime without any task text or image and without a
                        # second copy of the model competing for unified memory.
                        slot = LocalWeights(args.model_dir)
                        async with slot.session() as warm:
                            await warm.reset("Separate earlier instruction.")
                            await warm.decide("Reply with the word ready.", limit=24)
                            require(warm.pos > 0 and warm.used > 0)
                        load = warm.startup
                        require(warm.used == warm.pos == 0 and not warm.closed)
                        row = await read(device, slot.session(), text, index, warm=True)
                        require(warm.used == warm.pos == 0 and not warm.closed)
                        row["previous_load_s"] = round(load, 4)
                        if index != 5:
                            await slot.close()
                        else:
                            begin = slot._until - slot.idle_seconds
                            code = await asyncio.wait_for(warm.proc.wait(), slot.idle_seconds + 10)
                            lifetime = time.monotonic() - begin
                            require(
                                slot.idle_seconds - 0.05 <= lifetime < slot.idle_seconds + 10 and code == 0
                            )
                            report["idle_exit_s"] = round(lifetime, 3)
                            await slot.close()
                    else:
                        row = await read(device, local_model(args.model_dir), text, index, warm=False)
                    report["measurements"].append(row)
                    print("trial", index, reuse, row["exact"], row["answer_s"], flush=True)
            report["reset_after_each"] = True
        finally:
            await slot.close()
            live.cancel()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    verify()
    os.umask(0o077)
    report = dict(seed=args.seed, measurements=[])
    witness = Witness()
    with args.output.open("x") as output:
        try:
            with tempfile.TemporaryDirectory(dir=PROJECT / "runs/stream-decision") as folder:
                with guest(Path(folder), private_desktop=True) as parts:
                    verify_guest(parts[0], lambda key, **values: report.update({key: values}))
                    asyncio.run(run(parts, args, report))
        finally:
            report["host"] = witness.report()
            json.dump(report, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
