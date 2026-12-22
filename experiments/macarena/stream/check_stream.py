"""Offline contracts only. No mock responses or desktop benchmark scores."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sequence import FAST, NAVIGATION, EditGuard, edit_prompt
from terra import BINARY, MODEL, VisionClient, flatten, text

from skydive_agent.actions.parser import LineActionParser
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.agent.runtime import _FAST_OUTPUT


class SequenceChecks(unittest.TestCase):
    def test_prompt(self):
        image = {"type": "image", "url": "keep"}
        parts = [
            text("\n[user]\n"),
            text("Task " + _FAST_OUTPUT),
            image,
            text("\n[assistant]\n"),
            text(_FAST_OUTPUT),
        ]
        system, out = edit_prompt(SHARED_SYSTEM_PROMPT, parts)
        self.assertNotIn(NAVIGATION, system)
        self.assertIn(NAVIGATION, SHARED_SYSTEM_PROMPT)
        self.assertEqual(out[1], text("Task " + FAST))
        self.assertEqual(out[2:], parts[2:])
        self.assertEqual(parts[1], text("Task " + _FAST_OUTPUT))

    def test_prefix(self):
        system = {"role": "system", "content": "rules"}
        user = {"role": "user", "content": "task"}
        reply = {"role": "assistant", "content": "answer"}
        _, first = flatten([system, user])
        _, all_parts = flatten([system, user, reply, user])
        self.assertEqual(
            first + [text("\n[assistant]\n"), text("answer")] + first, all_parts
        )

    def test_hint_does_not_pollute_history(self):
        client = VisionClient(BINARY, MODEL)
        client.reuse = True
        original = [text("\n[user]\n"), text("first")]
        reused, sent = client.turn_input("rules", original, "first hint")
        self.assertFalse(reused)
        self.assertEqual(sent[:-1], original)
        self.assertIn("first hint", sent[-1]["text"])
        client.thread_id = "active"
        client.prefix_system = "rules"
        client.prefix = [*original, text("\n[assistant]\n"), text("answer")]
        delta = [text("\n[user]\n"), text("next")]
        history = client.prefix + delta
        reused, sent = client.turn_input("rules", history, "second hint")
        self.assertTrue(reused)
        self.assertEqual(sent[:-1], delta)
        self.assertIn("second hint", sent[-1]["text"])
        self.assertEqual(client.turn_input("rules", history, None), (True, delta))
        self.assertEqual(len(history), 6)
        for rules, parts in [
            ("updated", history),
            ("rules", history[1:]),
            ("rules", client.prefix + [text("unmarked")]),
            ("rules", client.prefix),
        ]:
            self.assertEqual(client.turn_input(rules, parts, None), (False, parts))
        client.reuse = False
        self.assertEqual(client.turn_input("rules", history, None), (False, history))

    def setUp(self):
        self.guard = EditGuard()
        self.i = 0

    def admit(self, line, change=0, ns=None, request=1, age=0):
        (cmd,) = LineActionParser().feed(line + "\n")
        self.i += 1
        if ns is None:
            ns = self.i * 500_000_000
        f = SimpleNamespace(frame=self.i, callback_ns=ns - age, pixels=self.i)
        return self.guard.admit(request, cmd, f, ns, lambda a, b: change)

    def test_edit(self):
        for line in ("click 150 300", "hotkey cmd+a", 'type "abc"'):
            self.assertIsNone(self.admit(line))
        self.assertTrue(self.admit('type "again"'))
        self.assertIsNone(self.admit('open_app "Notes"', request=2))

    def test_reject_changed(self):
        self.admit("click 100 20")
        self.assertEqual(self.admit("hotkey cmd+a", 0.03), "screen_changed")
        self.assertEqual(self.admit('type "abc"'), "screen_changed")

    def test_expired(self):
        self.admit("click 100 20")
        self.assertEqual(self.admit('type "abc"', ns=3_100_000_000), "expired")

    def test_stale(self):
        self.admit("click 100 20")
        self.assertEqual(self.admit('type "abc"', age=550_000_000), "stale")

    def test_unsafe_pairs(self):
        for i, pair in enumerate(
            [
                ("click 1 2", "click 3 4"),
                ("click 1 2", "press enter"),
                ("hotkey cmd+n", 'type "oops"'),
                ("hotkey cmd+a", "press delete"),
            ]
        ):
            self.assertIsNone(self.admit(pair[0], request=i))
            self.assertEqual(self.admit(pair[1], request=i), "not_same_field_edit")


if __name__ == "__main__":
    unittest.main()
