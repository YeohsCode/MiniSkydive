"""Matched prefix test with different current images. No real desktop or input."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import random
import re
import time
from pathlib import Path

from PIL import Image

from gguf_server import MODEL, server
from mlx_cache_probe import ticket
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT

QUESTION = "[MODE: FAST_ACTION] Read the current Arrival number. Say only its three digits."
HEADER = {"role": "system", "content": SHARED_SYSTEM_PROMPT}


def view(value, other, reverse, wide):
    picture = ticket(value, other, reverse)
    if wide:
        background = Image.new("RGB", (1280, 800), "#dbdfe4")
        background.paste(picture, (540, 324) if reverse else (50, 92))
        picture = background
    buf = io.BytesIO()
    picture.save(buf, "JPEG", quality=92)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    return {"role": "user", "content": [{"type": "text", "text": QUESTION},
                                        {"type": "image_url", "image_url": {"url": url}}]}


async def ask(client, messages, cache):
    data = dict(model=MODEL, messages=messages, temperature=0, seed=11, max_tokens=24, cache_prompt=cache)
    start = time.monotonic()
    response = await client.post("/v1/chat/completions", json=data)
    elapsed = time.monotonic() - start
    response.raise_for_status()
    value = response.json()
    usage = value["usage"]
    cached = usage["prompt_tokens_details"]["cached_tokens"]
    if not 0 <= cached <= usage["prompt_tokens"] or (not cache and cached):
        raise ValueError("Invalid prefix accounting")
    answer = value["choices"][0]["message"]["content"]
    return dict(s=round(elapsed, 4), prompt=usage["prompt_tokens"], cached=cached,
                output=usage["completion_tokens"], answer=answer)


async def run(directory, seed):
    rng = random.Random(seed)
    numbers = iter(rng.sample(range(100, 1000), 24))
    async with server(directory) as (client, startup):
        print(json.dumps(dict(model=MODEL, seed=seed, startup=round(startup, 4),
                              probe=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())), flush=True)
        for i in range(8):
            wide, archived, reuse_first = bool(i & 1), bool(i & 2), bool(i & 4) ^ bool(i & 1)
            old, new, distractor = next(numbers), next(numbers), next(numbers)
            initial = [HEADER, view(old, distractor, False, wide)]
            current = view(new, old, True, wide)
            prior = {"role": "user", "content": QUESTION + "\n[archived img seq=1 in history.txt]"}
            followup = None
            for reuse in (reuse_first, not reuse_first):
                # Force the parent through the same slot from scratch each time.
                # Never present the measured current frame twice in succession.
                parent = await ask(client, initial, False)
                if followup is None:
                    followup = [HEADER, prior if archived else initial[1],
                                dict(role="assistant", content=parent["answer"]), current]
                result = await ask(client, followup, reuse)
                result["correct"] = re.findall(r"\d+", result["answer"]) == [str(new)]
                digest = hashlib.sha256(json.dumps(followup).encode()).hexdigest()
                print(json.dumps(dict(pair=i, wide=wide, archived=archived, reuse=reuse, old=old,
                                      new=new, distractor=distractor, parent=parent, result=result,
                                      request=digest)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=20261226)
    args = parser.parse_args()
    asyncio.run(run(args.model_dir, args.seed))
