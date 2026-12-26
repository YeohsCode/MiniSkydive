"""Exercise only the historical candidate adapter, without a guest or live input."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import trial
from PIL import Image
from skydive_agent.actions.parser import parse_action_line


class AttributionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        v = self.video = object.__new__(trial.Video)
        v.env = Mock()
        v.w = SimpleNamespace(number=1)
        v.log = Mock()
        v.native = True
        v.guard = v.signal = v.anchor = None
        v.scheduler = Mock()
        v.request = 10
        v.action_seq = 0
        v.frame_pixels = {}
        px = Image.new("RGB", (1280, 800))
        v.current = lambda: SimpleNamespace(frame=50, pixels=px)
        v.after = AsyncMock(return_value=SimpleNamespace(frame=51, pixels=px))
        v.pending_candidate = (10, "next", parse_action_line("click 10 20"))
        self.enterContext(patch.object(trial, "window_by_id", return_value=v.w))

    def entries(self, name):
        return [k for (args, k) in self.video.log.call_args_list if args[0] == name]

    async def test_rejected_key_never_relabels_later_real_action(self):
        v = self.video
        self.assertIsNone(v.preview("press +", (1280, 800)))
        self.assertIsNone(v.preview("click 5000 2", (1280, 800)))
        v.pending_candidate = (10, "plus", parse_action_line("press +"))
        self.assertFalse((await v.execute(parse_action_line("press +"), None)).ok)
        self.assertIsNone(v.pending_candidate)
        v.request = 11
        self.assertTrue((await v.execute(parse_action_line("click 452 554"), None)).ok)
        self.assertIsNone(self.entries("dispatch")[0]["fast_candidate"])
        self.assertFalse(self.entries("candidate_acknowledged"))
        v.scheduler.mark_verified.assert_not_called()

    async def test_match_requires_both_request_and_arguments(self):
        v = self.video
        self.assertFalse((await v.execute(parse_action_line("click 10 21"), None)).ok)
        v.env.step.assert_not_called()
        self.assertIsNone(v.pending_candidate)
        v.pending_candidate = (9, "old", parse_action_line("click 10 20"))
        self.assertTrue((await v.execute(parse_action_line("click 10 20"), None)).ok)
        self.assertIsNone(self.entries("dispatch")[0]["fast_candidate"])

    async def test_received_is_not_verified(self):
        v = self.video
        cmd = v.preview("click 10 20", (1280, 800))
        v.env.step.assert_not_called()
        self.assertTrue((await v.execute(cmd, None)).ok)
        self.assertEqual(self.entries("dispatch")[0]["fast_candidate"], "next")
        self.assertEqual(self.entries("candidate_acknowledged"), [
            dict(request=10, candidate_id="next", action_id="a1", after=51)
        ])
        v.scheduler.mark_verified.assert_not_called()

    async def test_no_credit_for_denied_input(self):
        v = self.video
        v.env.step.side_effect = trial.InputDenied("blocked")
        self.assertFalse((await v.execute(parse_action_line("click 10 20"), None)).ok)
        self.assertFalse(self.entries("candidate_acknowledged"))
        v.scheduler.mark_verified.assert_not_called()
