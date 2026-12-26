"""Compare live video input widths on private, newly generated guest documents.

These are independent transcription checks, never whole-task scores. No image
or response text is logged. Each round permutes the order of the three widths.
"""

import argparse
import asyncio
import hashlib
import itertools
import json
import os
from pathlib import Path
import random
import tempfile
import time

from machine import guest
from storage import PROJECT, verify
from skydive_desk.device import Device, EDITOR
from skydive_desk.editing import Edit
from stream_decision.engine import local_model
from stream_decision.stream import VideoState


def samples(seed):
    rng = random.Random(seed)
    vocabulary = "Oak River Glen Copper Stone Arrow Olive Juniper Tulip Crane Anchor Silver Wave Blue Raven Orchid Spruce Hazel".split()
    rng.shuffle(vocabulary)
    for i, widths in enumerate(itertools.permutations((800, 960, 1280))):
        a, b, c = vocabulary[i * 3 : i * 3 + 3]
        yield i, widths, f"{a} {rng.randrange(100, 1000)} {b} {c}"


async def transcribe(device, directory, width):
    events = []
    async with local_model(directory) as model:
        state = VideoState(
            model,
            "Read the active macOS document from the live video.",
            width=width,
            log=lambda event, **row: events.append((event, row)),
        )
        await state.start()
        device.observer = state
        t = time.monotonic()
        async with asyncio.TaskGroup() as group:
            writer = group.create_task(state.run())
            try:
                await device.after(time.monotonic_ns() + 500_000_000)
                answer = await state.ask(
                    "Transcribe the text inside the document, excluding all interface elements. Output only the original text.",
                    limit=96,
                )
            finally:
                device.observer = None
                writer.cancel()
        first = next(v for k, v in events if k == "prefill")
        return answer, dict(
            wall_s=round(time.monotonic() - t, 3),
            startup_s=round(model.startup, 3),
            first_write_s=round(first["engine_s"], 3),
            tokens=first["visual"],
            writes=state.writes,
        )


async def run(parts, args):
    d = Device(*parts, lambda *a, **k: None)
    async with asyncio.TaskGroup() as group:
        source = group.create_task(d.live())
        try:
            await d.after(0)
            await d.launch(EDITOR)
            previous = ""
            for i, widths, text in samples(args.seed):
                if await d.replace_focused(Edit("field", True, previous, text), d.generation) is not True:
                    raise RuntimeError("No saved reference")
                previous = text
                for width in widths:
                    answer, metrics = await transcribe(d, args.model_dir, width)
                    got = answer.strip().split()
                    original = text.split()
                    print(
                        json.dumps(
                            dict(
                                seed=args.seed,
                                round=i,
                                width=width,
                                reference=hashlib.sha256(text.encode()).hexdigest(),
                                exact=answer.strip() == text,
                                tokens_in_place=sum(a == b for a, b in zip(got, original)),
                                **metrics,
                            )
                        ),
                        flush=True,
                    )
        finally:
            source.cancel()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    args = p.parse_args()
    os.umask(0o077)
    verify()
    with tempfile.TemporaryDirectory(dir=PROJECT / "runs/stream-decision") as temp:
        with guest(Path(temp), private_desktop=True) as parts:
            asyncio.run(run(parts, args))
