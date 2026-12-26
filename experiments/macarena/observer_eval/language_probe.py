"""Compare two real Vision language settings on identical English/mixed guest frames."""

import argparse
import asyncio
import io
import json
import os
import secrets
import subprocess
from pathlib import Path

from guest_keys import guest_script
from machine import guest
from scenarios import guest_command, inspect, normalized, prepare, read_result
from storage import PROJECT, sha, verify
from transfer import HAN, WORDS
from trial import Video, now

from skydive_agent.actions.parser import parse_action_line


def recognize(executable, view):
    image = io.BytesIO()
    view.pixels.save(image, format="PNG")
    results = []
    for languages in (["en-US"], ["zh-Hans", "en-US"]):
        data = subprocess.check_output([executable, *languages], input=image.getvalue(), timeout=25)
        results.append([r["text"] for r in json.loads(data)])
    return results


async def run(env, pid, window, cases, executable, log):
    video = Video(env, pid, window, lambda *a, **kw: None)
    case = dict(app="TextEdit", text="Unsent draft")
    async with asyncio.TaskGroup() as tg:
        stream = tg.create_task(video.live())
        await video.after(now())
        env.controller.verify_input()
        await prepare(env, case)
        for value in cases:
            for command in ("hotkey CMD+A", "type " + json.dumps(value, ensure_ascii=False), "hotkey CMD+S"):
                state = await inspect(env)
                if state["app"] != "TextEdit" or state["role"] != "AXTextArea" or state["modal"]:
                    raise RuntimeError("Unexpected guest field")
                await guest_command(env, guest_script(parse_action_line(command), (1280, 800), native=True))
                await asyncio.sleep(0.35)
            frame = await video.after(now())
            state = await read_result(env, case)
            first, second = await asyncio.to_thread(recognize, executable, frame)
            if (state["saved"] or "").rstrip("\r\n") != value:
                raise RuntimeError("Guest text does not match input")
            log(dict(
                event="read", text=value, frame=frame.frame, saved=True,
                english=normalized(value) in normalized(" ".join(first)),
                mixed=normalized(value) in normalized(" ".join(second)),
                observations=[first, second],
            ))
        stream.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    if not args.label.isalnum() or not args.reader.is_file():
        parser.error("provide a new label and a compiled reader")
    os.umask(0o077)
    verify()
    rng = secrets.SystemRandom()
    cases = [" ".join(rng.sample(WORDS, 3)) for _ in range(3)]
    for _ in range(3):
        a, b = rng.sample(WORDS, 2)
        cases.append(f"{a} {rng.choice(HAN)} {b}")
    rng.shuffle(cases)
    folder = PROJECT / "runs/observer26" / args.label
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "events.jsonl").open("x", buffering=1) as f:
        def save(row):
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print({k: v for k, v in row.items() if k in ("frame", "english", "mixed", "saved")})

        save(dict(event="plan", cases=cases, reader=sha(args.reader), script=sha(Path(__file__))))
        with guest(folder) as parts:
            asyncio.run(run(*parts, cases, args.reader, save))
