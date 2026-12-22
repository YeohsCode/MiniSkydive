"""Read-only checks for MacArena's asynchronous image fixture downloads."""

import json
import time

from storage import protocol


def source_image(label, task_id):
    rows = json.loads((protocol(label) / "tasks.json").read_text())
    return next(r for r in rows if r["id"] == task_id).get("source_image")


def inspect_image(controller, relative, *, wait=False):
    script = f"""python3 - <<'PYTHON'
from pathlib import Path
import hashlib, json
from PIL import Image
path = (Path.home() / {relative!r}).resolve()
assert path.is_relative_to(Path.home())
with Image.open(path) as image:
    image.load()
    print(json.dumps(dict(size=image.size, format=image.format,
                          sha256=hashlib.sha256(path.read_bytes()).hexdigest())))
PYTHON"""
    deadline = time.monotonic() + (45 if wait else 0)
    while True:
        response = controller.run_bash_script(script)
        if response and response.get("returncode") == 0:
            return json.loads(response["output"])
        if time.monotonic() >= deadline:
            if wait:
                raise RuntimeError(f"Missing or unreadable fixture: {response}")
            return {"unverified": str(response)[:400]}
        time.sleep(1)
