"""Guest only. Serve MacArena's original setup, controller and grading routes over loopback."""

import ast
import json  # noqa: F401
import os
import platform
import shlex  # noqa: F401
import subprocess
import sys
from pathlib import Path
from typing import List  # noqa: F401, UP035

import pyautogui
from flask import Flask, jsonify, request  # noqa: F401

if (
    os.environ.get("ARENA_GUEST") != "1"
    or Path.home() != Path("/Users/admin")
    or subprocess.check_output(["sysctl", "-n", "kern.hv_vmm_present"]).strip() != b"1"
):
    raise RuntimeError("Guest only")

app = Flask(__name__)
platform_name = platform.system()
logger = app.logger
# Use the pinned upstream bodies and decorators without importing unused
# accessibility/recording endpoints or exposing a debug server on the LAN.
source = Path("main.py").read_text()
names = {
    "_get_machine_architecture",
    "launch_app",
    "execute_command",
    "run_bash_script",
}
nodes = [
    node
    for node in ast.parse(source).body
    if isinstance(node, ast.FunctionDef) and node.name in names
]
if len(nodes) != len(names):
    raise RuntimeError("Wrong server version")
scope = dict(globals())
exec(compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"), scope)  # noqa: S102


@app.route("/screenshot")
def readiness():
    # SetupController.setup probes this route solely to check server reachability.
    # The actual display source is a persistent host ScreenCaptureKit session.
    w, h = pyautogui.size()
    return jsonify(width=w, height=h, source="ScreenCaptureKit", pid=os.getpid())


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(sys.argv[1]), threaded=True, debug=False)
