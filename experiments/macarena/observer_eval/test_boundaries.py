"""Interface checks only. No model calls, real inputs, scoring or holdout reads."""

import asyncio
import random
import unittest
from types import SimpleNamespace
from uuid import uuid4

from bench import changed, goal
from PIL import Image
from signals import Change, ChangeGate


class InstructionOnly(dict):
    """Fail if a new field (e.g. task ID, scoring target) enters the goal loop."""

    def __getitem__(self, key):
        if key not in {"instruction", "interrupt", "new_instruction"}:
            raise AssertionError(f"Unexpected goal dependency: {key}")
        return super().__getitem__(key)

    def get(self, key, default=None):
        return self[key] if key in self else default

    def __iter__(self):
        raise AssertionError("Do not send case metadata")

    keys = items = values = __iter__


class TestInstructionBoundary(unittest.IsolatedAsyncioTestCase):
    async def test_goal_and_revision_use_only_verbatim_user_input(self):
        for revise in (False, True):
            expected = [f"查看 {uuid4().hex}"]
            hidden = uuid4().hex
            case = InstructionOnly(
                instruction=expected[0], id=hidden, saved=hidden,
                visible=[hidden], ready=hidden, obsolete=hidden, holdout=True,
            )
            if revise:
                expected.append(f"Correction: inspect {uuid4().hex}")
                case.update(interrupt="revision", new_instruction=expected[1])

            submitted = []
            interrupted = asyncio.Event()

            def record(*args, **kwargs):
                self.assertNotIn(hidden, repr((args, kwargs)))

            record.first_call = asyncio.Event()

            async def submit(text, *, wait):
                self.assertTrue(wait)
                submitted.append(text)
                record.first_call.set()
                if revise and len(submitted) == 1:
                    await interrupted.wait()
                return {"status": "captured"}

            async def stop(*, reason):
                self.assertEqual(reason, "user_stop")
                interrupted.set()

            runtime = SimpleNamespace(submit_text=submit, stop_current=stop)
            video = SimpleNamespace(log=record, gate=None, safety_stop=asyncio.Event())
            self.assertEqual(await asyncio.wait_for(goal(runtime, None, case, video), 3), "captured")
            self.assertEqual(submitted, expected)
            self.assertEqual(interrupted.is_set(), revise)


class TestObserverBoundary(unittest.TestCase):
    def test_same_pixels_have_same_effect_across_text_and_window_ids(self):
        rng = random.Random(20261226)
        for _ in range(32):
            size = rng.randrange(160, 500), rng.randrange(160, 500)
            x, y = [rng.randrange(n) for n in size]
            level = rng.randrange(32)
            tag = uuid4().hex
            events = []
            gate = ChangeGate(changed, lambda *a, **k: events.append((a, k)))
            window = rng.randrange(1, 2**31)
            offset = rng.randrange(1, 10000)

            def view(i, color):
                return SimpleNamespace(
                    window=window, frame=i + offset, callback_ns=i * 1_000_000,
                    pixels=Image.new("RGB", size, (color,) * 3),
                )

            before = view(10, level)
            after = view(150, level + 200)
            current = view(300, level + 200)
            gate.begin(1, before, 11_000_000, True)
            gate.receive(Change(after, 220_000_000, 1), current, 301_000_000)
            for verb, args in (("type", {"text": tag}), ("type", {"text": "其他"}),
                               ("click", {"x": x, "y": y})):
                cmd = SimpleNamespace(verb=verb, args=args)
                self.assertTrue(gate.veto(cmd, current, 302_000_000))
                self.assertFalse(gate.veto(cmd, view(305, level), 306_000_000))
            self.assertEqual(
                gate.begin(2, current, 308_000_000, False),
                "The screen changed since the previous view. Check the latest image.",
            )
            self.assertNotIn(tag, repr(events))
