"""Pinned MacArena desktop environment for an already booted local macOS guest."""

import importlib.machinery
import importlib.util
import json
import sys

from storage import ARENA, PROJECT

sys.path.insert(0, str(ARENA))
sys.path.append(str(PROJECT / ".local/arenaenv/lib/python3.12/site-packages"))
# Only list-based macOS evaluators are admitted. Keep metrics.utils available for
# SetupController without eagerly importing Linux, Azure and Office evaluators.
for package in ("metrics", "getters"):
    name = "desktop_env.evaluators." + package
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [str(ARENA / "desktop_env/evaluators" / package)]
    sys.modules[name] = importlib.util.module_from_spec(spec)

from desktop_env.controllers.python import PythonController
from desktop_env.controllers.setup import SetupController
from desktop_env.desktop_env import DesktopEnv


class InputDenied(RuntimeError):
    """The guest rejected a keyboard command before posting any input."""


class LaunchFailed(RuntimeError):
    """No unambiguous bundle was launched inside this guest."""


class CheckedController(PythonController):
    def verify_input(self):
        # Use the exact same Python process path as a real action. macOS can
        # drop all posted events despite a successful HTTP 200 and exit code.
        response = self.execute_python_command(
            "import Quartz, json, sys; "
            "allowed = bool(Quartz.CGPreflightPostEventAccess()); "
            "start = tuple(pyautogui.position()); "
            "target = (120, 120) if start != (120, 120) else (180, 180); "
            "pyautogui.moveTo(*target) if allowed else None; "
            "moved = tuple(pyautogui.position()) == target; "
            "pyautogui.moveTo(*start) if allowed else None; "
            "restored = tuple(pyautogui.position()) == start; "
            "print(json.dumps(dict(python=sys.executable, allowed=allowed, "
            "moved=moved, restored=restored)))"
        )
        evidence = json.loads(response["output"])
        if not all(evidence[k] is True for k in ("allowed", "moved", "restored")):
            raise RuntimeError(f"Guest input unavailable before setup: {evidence}")
        return evidence

    def execute_python_command(self, command):
        response = super().execute_python_command(command)
        if response and response.get("returncode") == 78:
            raise LaunchFailed(
                "Could not resolve or launch that app. Check its name in Finder."
            )
        if response and response.get("returncode") == 77:
            raise InputDenied("Focus is unknown or a restricted application is active.")
        if not response or response.get("returncode") != 0:
            raise RuntimeError(f"Guest action error: {str(response)[:300]}")
        return response


class Environment(DesktopEnv):
    def __init__(self, port, cache, *, dimensions=(1920, 1200)):
        self.local_port = port
        self.guest_dimensions = dimensions
        super().__init__(
            provider_name="utm",
            path_to_vm="MacArena",
            snapshot_name="MacArena",
            action_space="pyautogui",
            cache_dir=str(cache),
            screen_size=dimensions,
            require_a11y_tree=False,
            require_terminal=False,
            os_type="macOS",
        )

    def _start_emulator(self):
        self.vm_ip = "127.0.0.1"
        self.server_port = self.local_port
        self.controller = CheckedController(self.vm_ip, self.local_port)
        self.controller.retry_times = 1
        self.setup_controller = SetupController(
            vm_ip=self.vm_ip,
            server_port=self.local_port,
            cache_dir=self.cache_dir_base,
            client_password=self.client_password,
            screen_width=self.guest_dimensions[0],
            screen_height=self.guest_dimensions[1],
        )

    def _get_obs(self):
        # No disk capture. SkyDiveRuntime gets its frames from the VM's live window stream.
        return {"instruction": self.instruction}

    def close(self):
        # The outer context owns the VM, clone and SSH tunnel.
        pass

    def _revert_to_snapshot(self):
        raise RuntimeError("Always boot a new MacArena clone")
