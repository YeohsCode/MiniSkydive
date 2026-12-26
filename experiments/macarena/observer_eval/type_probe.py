"""Unscored parser to native-input check. No model, pointer input or host dispatch."""
import argparse
import asyncio
import json
import secrets
import subprocess
from pathlib import Path

from bench import HERE, ROOT, Journal, ready
from gguf_eval import DocumentVideo
from machine import guest
from scenarios import normalized, ocr, prepare, read_result
from storage import PROJECT, sha, verify
from trial import now

from skydive_agent.actions.parser import LineActionParser, parse_action_line


def payload(text):
    parser = LineActionParser()
    for char in 'type "' + text:
        if parser.feed(char):
            raise ValueError("Premature dispatch")
    paste, = parser.feed('"\n')
    if (parser.flush() or paste.verb != "type" or paste.args != {"text": text}
            or parse_action_line(paste.raw).args != paste.args):
        raise ValueError("Unexpected command")
    return paste


async def probe(env, pid, window, log):
    video = DocumentVideo(env, pid, window, log, "local")
    video.env.required_bundle = "com.apple.TextEdit"
    case = {"app": "TextEdit", "text": "Probe sheet", "ready": "Probe sheet"}
    text = f"Start {secrets.randbelow(900)+100}\nclick 20 30\nVERIFY\nFinish {secrets.randbelow(900)+100}"
    paste = payload(text)
    await prepare(env, case)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await ready(video, env, case)
        if (await read_result(env, case))["saved"].strip() != case["text"]:
            raise ValueError("Unexpected document")
        log("begin")
        for i, cmd in enumerate((parse_action_line("press cmd+a"), paste, parse_action_line("press cmd+s")), 1):
            state = await read_result(env, case)
            if state.get("modal") or state.get("title") != "Brief.rtf" or state.get("bundle") != "com.apple.TextEdit":
                raise ValueError("Target lost")
            video.request = i
            reply = await video.execute(cmd, video.frame(i))
            if not reply.ok or video.safety_stop.is_set():
                raise ValueError("Stopped")
        await asyncio.sleep(.8)
        final = await video.after(now())
        state = await read_result(env, case)
        lines = await asyncio.to_thread(ocr, final)
        log("end", frame=final.frame, callback=final.callback_ns, expected=text, state=state, lines=lines)
        stream.cancel()
    matches = (state["saved"].rstrip("\r\n") == text and state["bundle"] == "com.apple.TextEdit" and
               not state["modal"] and normalized(text) in normalized(" ".join(lines)))
    return dict(exact=matches, final=final.frame, commands=[e["verb"] for e in log.events if e["event"] == "dispatch"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    label = parser.parse_args().label
    if not label.isalnum():
        parser.error("Use a new label")
    verify()
    for name in ("type", "gguf8", "development8"):
        subprocess.run(["shasum", "-a", "256", "-c", HERE / f"revisions/{name}.sha256"],
                       cwd=PROJECT, check=True, stdout=subprocess.DEVNULL)
    folder = ROOT / label
    folder.mkdir(mode=0o700, exist_ok=False)
    path = folder / "events.jsonl"
    with path.open("x", buffering=1) as out, guest(folder) as parts:
        journal = Journal(out)
        journal("probe", code=sha(Path(__file__)), manifest=sha(HERE / "revisions/gguf8.sha256"))
        if not parts[0].controller.verify_input()["allowed"]:
            raise RuntimeError("Input unavailable")
        result = asyncio.run(probe(*parts, journal))
    print(json.dumps(dict(result, sha256=sha(path))))
    if not result["exact"] or result["commands"] != ["press", "type", "press"]:
        raise SystemExit("Evidence incomplete")
