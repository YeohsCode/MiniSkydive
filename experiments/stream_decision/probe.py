"""Clocked synthetic input, separate from the real guest and whole-task scores."""
import argparse
import asyncio
import hashlib
import itertools
import json
import random
import re
import time
from pathlib import Path

from PIL import Image

from helljumper.contracts import Frame
from mlx_cache_probe import ticket
from stream_decision.engine import local_model
from stream_decision.stream import VideoState


SYSTEM = ("Read a live screen stream in timestamp order. A rectangle updates only that part of "
          "the preceding screen. Answer questions only from the observed stream. Use ? for unknown values.")
MODES = ("last", "full", "delta")


def fixture(code, other, flip, offset):
    canvas = Image.new("RGB", (1280, 800), "#d6dadf")
    canvas.paste(ticket(code, other, flip), offset)
    return canvas


async def sequence(model, mode, number, values, *, stress=False):
    records = []
    state = VideoState(model, SYSTEM, mode=mode, width=640, log=lambda k, **v: records.append(dict(kind=k, **v)))
    await state.start()
    interval = 250 if stress else 1250
    seed = random.Random(number)
    loc = (seed.randrange(15, 620), seed.randrange(15, 390))
    images = [fixture(v, values[-1], bool(number % 2 and i % 2), loc) for i, v in enumerate(values[:-1])]
    digest = hashlib.sha256()
    for image in images:
        digest.update(image.tobytes())
    async with asyncio.TaskGroup() as group:
        writer = group.create_task(state.run())
        start = time.monotonic()
        # Source clock is independent of the consumer and of the later question.
        for index in range(len(images) * (1 if stress else 5)):
            pts = index * 250
            await asyncio.sleep(max(0, start + pts/1000 - time.monotonic()))
            state.feed(Frame(index, pts, images[pts // interval], callback_ns=time.monotonic_ns()))
        await asyncio.sleep(max(0, start + len(images)*interval/1000 - time.monotonic()))
        asked = model.used
        answer = await state.ask(
            f"What was the Arrival number at {interval}ms and what is it now? "
            "Output the two numbers separated by a comma, in that order. Write ? for an unseen value.", 128)
        writer.cancel()
    parsed = re.findall(r"\d+|\?", answer)
    return dict(mode=mode, trial=number, stress=stress, stream=digest.hexdigest(),
                before_question=asked, values=values[:-1], answer=answer,
                past=len(parsed) == 2 and parsed[0] == str(values[1]),
                current=bool(parsed and parsed[-1] == str(values[-2])),
                stats=state.stats(), events=records)


async def run(directory, seed):
    rng = random.Random(seed)
    async with local_model(directory) as model:
        print(json.dumps(dict(seed=seed, startup=model.startup, capacity=model.capacity)), flush=True)
        for i, order in enumerate(itertools.permutations(MODES)):
            values = rng.sample(range(100, 1000), 4)
            for mode in order:
                print(json.dumps(await sequence(model, mode, i, values)), flush=True)
        values = rng.sample(range(100, 1000), 25)
        for mode in ("full", "delta"):
            print(json.dumps(await sequence(model, mode, 6, values, stress=True)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=1226)
    args = parser.parse_args()
    asyncio.run(run(args.model_dir, args.seed))
