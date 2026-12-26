"""Offline Qwen3-VL cache probe. No GUI actions, screen data or task scores.

Run with HF_HUB_OFFLINE=1 and PYTHONPATH=src. To compare versions, put the
corresponding checkout's src first on PYTHONPATH and pass the same --model.
"""

import argparse
import json
import os
import random
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from skydive_agent.llm.mlx_vlm_server import MLXVLMBackend, MLXVLMServerConfig


def turn(role, text, image=False):
    content = [{"type": "text", "text": text}, {"type": "image"}] if image else text
    return {"role": role, "content": content}


def ticket(number, other, reverse):
    """In-memory UI fixture. The requested number swaps rows between turns."""
    img = Image.new("RGB", (640, 384), "#f2f3f6")
    draw = ImageDraw.Draw(img)
    path = "/System/Library/Fonts/Helvetica.ttc"
    title = ImageFont.truetype(path, 26)
    text = ImageFont.truetype(path, 44)
    draw.text((44, 32), "Station report", font=title, fill="#373e4d")
    rows = [("Arrival", number), ("Departure", other)]
    for i, (label, value) in enumerate(rows[::-1] if reverse else rows):
        top = 96 + 126 * i
        draw.rounded_rectangle((36, top, 604, top+103), radius=10, fill="white")
        draw.text((58, top+22), label, font=text, fill="#222538")
        draw.text((480, top+22), str(value), font=text, fill="#222538")
    return img


def run(model, long, frames=False, pruned=False, *, discard_system=False, forms=None):
    if not model.is_dir() or os.getenv("HF_HUB_OFFLINE") != "1":
        raise RuntimeError("Use installed weights and HF_HUB_OFFLINE=1")
    cfg = MLXVLMServerConfig(model=str(model), max_kv_tokens=16384 if long or pruned or forms is not None else 2048)
    engine = MLXVLMBackend(cfg)
    images = {"r": Image.new("RGB", (384, 256), "red"), "b": Image.new("RGB", (384, 256), "blue")}
    print(json.dumps({"model": model.name, "budget": cfg.max_kv_tokens, "load_s": engine.load_elapsed_s}))

    def ask(sid, messages, keys="r", cancel=False, *, report=False):
        started = time.monotonic()
        stream = engine.stream_chat(
            messages=messages,
            images=[images[key] for key in keys],
            image_keys=list(keys),
            max_tokens=8,
            temperature=0.0,
            enable_thinking=False,
            session_id=sid,
        )
        if cancel:
            next(stream)
            stream.close()
            return
        answer = ""
        usage = {}
        for text, data in stream:
            answer += text
            usage = data or usage
        print(
            json.dumps(
                {
                    "id": sid,
                    "turns": len(messages),
                    "answer": answer,
                    "s": round(time.monotonic() - started, 3),
                    "input": usage["prompt_tokens"],
                    "cached": usage["prompt_tokens_details"]["cached_tokens"],
                }
            ),
            flush=True,
        )
        return (answer, usage) if report else answer

    initial = [turn("system", "Answer in one English word."), turn("user", "Name this color.", True)]
    if pruned or forms is not None:
        from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT

        # The system prompt is the one used by a one-input desktop session.
        # Dropping a historical image must never implicitly keep its content.
        header = turn("system", SHARED_SYSTEM_PROMPT)
        question = "[MODE: FAST_ACTION] Say only the name of the current color in English."
        expected = "blue"
        if forms is not None:
            first, second, distractor = random.Random(forms).sample(range(100, 1000), 3)
            images = {"r": ticket(first, distractor, False), "b": ticket(second, first, True)}
            question = "[MODE: FAST_ACTION] Read the current Arrival number. Say only its three digits."
            expected = str(second)
            print(json.dumps(dict(seed=forms, first=first, second=second, distractor=distractor)))
        prior = [header, turn("user", question, True)]
        before = ask("archive", prior)
        if discard_system:
            # Comparison on the same code, model and inputs, changing only the
            # optional system checkpoint when the historical prefix is edited.
            engine._sessions["archive"].system = None
        history = [
            header, turn("user", question + "\n[archived img seq=1 in history.txt]"),
            turn("assistant", before), turn("user", question, True),
        ]
        after, reused = ask("archive", history, "b", report=True)
        cold, fresh = ask("fresh", history, "b", report=True)
        assert after == cold and reused["prompt_tokens"] == fresh["prompt_tokens"]
        assert expected in after.lower()
        if discard_system:
            assert reused["prompt_tokens_details"]["cached_tokens"] == 0
        altered = [turn("system", "Answer in one English word."), *history[1:]]
        changed, reset = ask("archive", altered, "r", report=True)
        assert reset["prompt_tokens_details"]["cached_tokens"] == 0
        assert (str(first) if forms is not None else "red") in changed.lower()
        return
    if frames:
        # Stage a superseded frame and then the real one. Compare against a
        # new session with exactly the messages that were sent to the server.
        for index, (hint, actual, key) in enumerate(
            (
                ("Name this new color.", "Name this new color.", "b"),
                ("Ignore this image.", "Name this new color.", "b"),
                ("Name this new color.", "Name this new color.", "r"),
            )
        ):
            sid = f"live-{index}"
            response = ask(sid, initial)

            def ingest(seq, image, *, sid=sid, hint=hint):
                return engine.ingest_video_frame(
                    image=images[image],
                    image_key=image,
                    session_id=sid,
                    frame_seq=seq,
                    text_before_image=hint,
                )

            first, second, late = ingest(1, "r"), ingest(2, "b"), ingest(1, "r")
            print(json.dumps({"initial": first, "latest": second, "out_of_order": late}))
            assert first["ok"] and second["ok"] and first["cached_tokens"] == second["cached_tokens"]
            assert not late["ok"] and late["reason"] == "stale_frame"
            messages = [*initial, turn("assistant", response), turn("user", actual, True)]
            live, used = ask(sid, messages, "r" + key, report=True)
            cold, fresh = ask(f"fresh-{index}", messages, "r" + key, report=True)
            assert live == cold and used["prompt_tokens"] == fresh["prompt_tokens"]
            consumed = used["prompt_tokens_details"]["cached_tokens"] == second["cached_tokens"]
            assert consumed == (hint == actual and key == "b")
        return
    red = ask("edit", initial)
    edited = [*initial, turn("assistant", "Purple"), turn("user", "Repeat your last answer verbatim.")]
    edit = ask("edit", edited)
    cold = ask("cold", edited)
    ask("cancel", initial, cancel=True)
    recovered = ask("cancel", edited)
    response = ask("frame", initial)
    frame = engine.ingest_video_frame(image=images["b"], image_key="b", session_id="frame", frame_seq=17)
    print(json.dumps({"frame": frame}), flush=True)
    blue = ask(
        "frame", [*initial, turn("assistant", response), turn("user", "Name the new color.", True)], "rb"
    )
    print(
        json.dumps(
            {
                "edit_matches_cold": edit == cold,
                "cancel_matches_cold": recovered == cold,
                "colors": [red, blue],
            }
        ),
        flush=True,
    )

    # Deliberately cross the threshold with the second prompt; keep the same
    # history on all subsequent turns. No network or capture latency included.
    history = [
        turn("system", "Answer in one word. Ignore filler." + " ok" * (cfg.max_kv_tokens - 480)),
        turn("user", "Name this color.", True),
    ]
    keys = ""
    for i in range(4):
        keys += "rb"[i % 2]
        answer = ask("budget", history, keys)
        history += [
            turn("assistant", answer),
            turn("user", (" ok" * 550 if i == 0 else "") + " Name this new color.", True),
        ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=Path(".local/models/qwen3-vl-4b-instruct-4bit"))
    parser.add_argument("--long", action="store_true")
    variants = parser.add_mutually_exclusive_group()
    variants.add_argument("--frames", action="store_true")
    variants.add_argument("--pruned", action="store_true")
    variants.add_argument("--forms", type=int, metavar="SEED")
    parser.add_argument("--discard-system", action="store_true")
    args = parser.parse_args()
    if args.discard_system and not (args.pruned or args.forms is not None):
        parser.error("--discard-system requires --pruned or --forms")
    run(args.model, args.long, args.frames, args.pruned, discard_system=args.discard_system, forms=args.forms)
