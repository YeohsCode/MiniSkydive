"""Adapter regressions only. No model, VM, host input events or task scores."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

import anyio
from actions import FOCUS_CHECK, script
from guest_keys import guest_script
from terra import BINARY, MODEL, VisionClient

from skydive_agent.actions.parser import parse_action_line


def generate(line):
    return guest_script(parse_action_line(line), (1280, 800), native=True)


class KeyTests(unittest.TestCase):
    def test_explicit_arrow(self):
        cmd = generate("hotkey CMD+SHIFT+LEFT")
        self.assertTrue(cmd.startswith(FOCUS_CHECK))
        self.assertIn("None, 123, press", cmd)
        self.assertIn("CGEventSetFlags(down, 1179648)", cmd)
        self.assertIn("CGEventSetFlags(up, 0)", cmd)
        self.assertIn("CGEventSetFlags(down, 0)", generate("press x"))
        compile(cmd, "<guest>", "exec")

    def test_forward_delete(self):
        self.assertIn("None, 117, press", generate("press DELETE_FORWARD"))
        self.assertIn("None, 51, press", generate("press BACKSPACE"))

    def test_reject_unsupported(self):
        for line in (
            "hotkey CMD+SPACE",
            "hotkey SUPER+SPACE",
            "press UNKNOWN",
            "hotkey J+K",
            "hotkey CMD+ALT",
            'type "Terminal"',
            "click 2000 40",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                generate(line)

    def test_other_actions_unchanged(self):
        for line in ('type "ordinary text"', "click 123 456"):
            self.assertEqual(generate(line), script(parse_action_line(line), (1280, 800), native=True))


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_reaps_child_even_in_cancel_scope(self):
        client = VisionClient(BINARY, MODEL)
        self.addAsyncCleanup(client.close)
        client.temp = tempfile.TemporaryDirectory()
        folder = Path(client.temp.name)
        child = client.proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(10)",
            cwd=folder,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        client.thread_id, client.prefix, client.prefix_system = "old", ["old"], "old"
        with anyio.CancelScope() as scope:
            scope.cancel()
            await client.close()
        self.assertIsNotNone(child.returncode)
        self.assertFalse(folder.exists())
        for name in ("proc", "temp", "thread_id", "prefix", "prefix_system"):
            self.assertIsNone(getattr(client, name), name)
        await client.close()


if __name__ == "__main__":
    unittest.main()
