"""Preflight checks only. No episode, model response or benchmark score."""

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import Quartz
from actions import script
from environment import Environment
from helljumper.models.weights import MANIFEST
from helljumper.models.weights import verify as weights
from relay import ChangeRelay
from storage import ARENA, HERE, verify
from trial import MODELS, RAM, UP, load_config, skydive_agent

from skydive_agent.actions.parser import LineActionParser


def parse(line):
    (cmd,) = LineActionParser().feed(line + "\n")
    return script(cmd, (1280, 800))


class Preflight(unittest.TestCase):
    def test_coordinates(self):
        self.assertIn("1919,1199", parse("click 1279 799"))
        self.assertIn("clicks=2", parse("double_click 0 0"))
        with self.assertRaises(ValueError):
            parse("click 1279 800")

    def test_input(self):
        self.assertIn("command", parse("hotkey CMD+A"))
        self.assertIn("pbcopy", parse('type "two words"'))
        self.assertIn("hotkey", parse('open_app "Notes"'))
        with self.assertRaises(ValueError):
            parse('open_app "Terminal"')
        for command in (
            'type "Terminal"',
            'type "TERMINAL.app"',
            "hotkey cmd+space",
            "hotkey meta+space",
        ):
            with self.assertRaises(ValueError):
                parse(command)
        with self.assertRaises(ValueError):
            parse('open_url "file:///tmp"')
        for line in (
            'type "Quoted text"',
            "scroll 50 60 0 240",
            "drag 0 0 500 500",
            "press escape",
        ):
            compile(parse(line), "<guest input>", "exec")

    def test_native_launcher(self):
        def launch(name):
            (cmd,) = LineActionParser().feed(f'open_app "{name}"\n')
            return script(cmd, (1280, 800), native=True)

        for name in ("Terminal", "终端", "script-editor", "-a", "../Finder", "iTerm2"):
            with self.assertRaises(ValueError):
                launch(name)
        action = launch("设置")
        self.assertIn("System Settings", action)
        self.assertNotIn("hotkey", action)
        self.assertIn("/usr/bin/open", action)
        compile("import time; " + action, "<guest launch>", "exec")

    def test_relay(self):
        sent, events = [], []
        relay = ChangeRelay(
            lambda **kw: sent.append(kw),
            lambda f, seq: seq,
            lambda a, b: abs(a - b),
            lambda kind, **kw: events.append(kw),
        )

        def offer(seq, pixels, ms, latency=100, lag=10):
            now = ms * 1_000_000
            event = SimpleNamespace(
                frame=seq,
                metrics={"commit": seq, "callback_ns": now - latency * 1_000_000},
            )
            frame = SimpleNamespace(
                frame=seq, pixels=pixels, callback_ns=now - lag * 1_000_000
            )
            relay.refresh(event, frame, now)

        offer(1, 1, 1000)
        relay.seen(SimpleNamespace(frame=2, pixels=0))
        offer(2, 1, 2000)
        offer(3, 0.01, 3000)
        offer(4, 1, 4000, 2600)
        offer(5, 1, 5000, 800, 600)
        self.assertFalse(sent)
        offer(6, 1, 6000)
        offer(7, 0, 6200)
        offer(8, 1, 6800)
        offer(9, 0, 7000)
        self.assertEqual([s["frame"] for s in sent], [6, 9])
        self.assertEqual([e["previous"] for e in events], [2, 6])

    def test_environment(self):
        self.assertTrue(RAM.is_mount() and Quartz.CGPreflightScreenCaptureAccess())
        self.assertTrue(Path(skydive_agent.__file__).resolve().is_relative_to(UP))
        self.assertEqual(load_config(UP / "config.toml").agent.max_steps_per_task, 36)
        tasks = verify(os.getenv("ARENA_BATCH", "authorized"))
        with tempfile.TemporaryDirectory() as path:
            env = Environment(1, path)
            for task in tasks.values():
                env._set_task_info(task)
                self.assertEqual(env._get_evaluator_type(), "macosworld")
                self.assertEqual(env.instruction, task["instruction"])
                if task.get("pre_command"):
                    self.assertEqual(
                        env.config[0]["parameters"]["command"], task["pre_command"]
                    )
                else:
                    self.assertEqual(env.config, [])
                self.assertEqual(env.evaluator, task["evaluator"])

    def test_service(self):
        source = ast.parse((ARENA / "vm_files/server/main.py").read_text())
        required = {
            "_get_machine_architecture",
            "launch_app",
            "execute_command",
            "run_bash_script",
        }
        self.assertTrue(
            required <= {n.name for n in source.body if isinstance(n, ast.FunctionDef)}
        )
        self.assertEqual(len(json.loads((HERE / "tasks.json").read_text())), 5)

    def test_models(self):
        for name in dict.fromkeys(filter(None, MODELS.values())):
            if os.getenv("CHECK_WEIGHTS") == "1":
                self.assertTrue(weights(name).is_dir())
            print(name, MANIFEST[name]["revision"])


if __name__ == "__main__":
    unittest.main()
