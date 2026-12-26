"""Protocol tests without credentials, network, UI events or model inference."""

import asyncio
import base64
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from helljumper.contracts import Frame
from stream_decision.engine import literal, Worker
from stream_decision.fc55 import action_of, Calls, initialize, private_key, private_route, session, video_unit
from stream_decision.stream import VideoState, crop_change


def sample(i, color="black", gap=False, window=3):
    return Frame(
        i,
        i * 250,
        Image.new("RGB", (256, 160), color),
        window=window,
        callback_ns=time.monotonic_ns(),
        discontinuity="lost" if gap else None,
    )


class Counter:
    capacity = 4096
    used = 0

    def __init__(self):
        self.images = []
        self.text = []

    async def reset(self, system):
        self.used = 10
        return self

    async def ingest(self, text, image):
        self.images.append(image.size)
        self.used += 61
        return SimpleNamespace(used=self.used, visual=60, added=61, pos=self.used - 40, seconds=0.1)

    async def decide(self, text, limit):
        self.text.append(text)
        self.used += 8
        info = SimpleNamespace(used=self.used, visual=0, added=4, first=0.02, seconds=0.08)
        return "done", info, info, info


class VideoTests(unittest.IsolatedAsyncioTestCase):
    async def open_stream(self, mode="full"):
        self.log = []
        self.counter = Counter()
        state = VideoState(
            self.counter, "observe", mode=mode, hz=24, log=lambda key, **x: self.log.append((key, x))
        )
        await state.start()
        writer = asyncio.create_task(state.run())

        async def cleanup():
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        return state

    async def test_writer_before_decision(self):
        s = await self.open_stream()
        s.feed(sample(0))
        await asyncio.wait_for(s.barrier(), 1)
        self.assertEqual(self.counter.images, [(256, 160)])
        s.feed(sample(1))
        await s.ask("what now?")
        self.assertEqual(1, len(self.counter.images))
        self.assertEqual(1, s.basis.frame)
        self.assertEqual(["what now?"], self.counter.text)
        self.assertTrue(s.current())
        s.feed(sample(2, "navy"))
        self.assertFalse(s.current())
        with self.assertRaises(RuntimeError):
            await s.run()

    async def test_overlap_keeps_latest_with_gap(self):
        s = await self.open_stream("delta")
        s.feed(sample(0))
        await s.barrier()
        s.feed(sample(1, "red", True))
        s.feed(sample(2, "black"))
        s.feed(sample(3, "green"))
        await s.barrier()
        self.assertEqual((3, 1, 2, 2), (s.applied.frame, s.epoch, s.writes, s.overwritten))
        self.assertIn("gap", [data.get("reason") for _, data in self.log])
        self.assertEqual(2, len(self.counter.images))

    async def test_rollover_discards_previous_canvas(self):
        s = await self.open_stream("delta")
        s.feed(sample(0))
        await s.barrier()
        self.counter.used = 3200
        view = sample(1)
        view.pixels.putpixel((1, 3), (0, 0, 255))
        s.feed(view)
        await s.barrier()
        self.assertEqual((1, (256, 160)), (s.epoch, self.counter.images[-1]))
        self.assertIn("capacity", [data.get("reason") for _, data in self.log])
        with self.assertRaises(RuntimeError):
            await s.ask("x" * 4300)

    async def test_identity_and_order(self):
        s = await self.open_stream()
        s.feed(sample(0))
        for f in (sample(0), sample(1, window=4), Frame(2, 3, Image.new("RGB", (1, 1)))):
            with self.assertRaises(ValueError):
                s.feed(f)
        with self.assertRaises(RuntimeError):
            await s.start()

    async def test_cancellation_invalidates_pipe(self):
        class Sink:
            def write(self, _):
                pass

            async def drain(self):
                await asyncio.Event().wait()

        worker = Worker(SimpleNamespace(stdin=Sink()), 4096, 0)
        task = asyncio.create_task(worker.call("test"))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(RuntimeError):
            await worker.call("again")

    async def test_grammar_applies_to_one_decision_without_changing_frame_protocol(self):
        from unittest.mock import AsyncMock
        from skydive_desk.editing import EDITOR_ACTIONS

        worker = Worker(None, 16384, 0)
        worker.call = AsyncMock(return_value=SimpleNamespace(added=1, text="done"))
        await worker.decide("next", 77, grammar=EDITOR_ACTIONS)
        self.assertEqual(
            worker.call.await_args_list[1].args,
            (f"constrain 77 {len(EDITOR_ACTIONS.encode())}", EDITOR_ACTIONS.encode()),
        )
        await worker.decide("unrelated", 22)
        self.assertEqual(worker.call.await_args_list[4].args, ("generate 22",))
        worker.call.reset_mock()
        for grammar in ("", "\0", "x" * 16385):
            with self.assertRaises(ValueError):
                await worker.decide("next", grammar=grammar)
        worker.call.assert_not_awaited()

    def test_crop_without_task_knowledge(self):
        before = sample(0).pixels
        after = before.copy()
        after.putpixel((2, 5), (255, 0, 0))
        self.assertEqual((0, 0, 51, 54), crop_change(before, after))
        self.assertIsNone(crop_change(before, sample(1, "green").pixels))
        for value in ("before<|im_end|>", "<__media__>", "\0"):
            with self.assertRaises(ValueError):
                literal(value)


class FCProtocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.calls = Calls(lambda key, **kw: self.events.append((key, kw)), serial=True)

    def event(self, typ, **kw):
        return self.calls.accept(dict(type="response." + typ, unit_index=self.calls.index, **kw))

    def start(self, task=True, ack=()):
        index = self.calls.index + 1
        self.calls.frames[str(index)] = sample(index)
        return self.calls.accept(
            dict(
                type="response.unit.started",
                input_id=str(index),
                unit_index=index,
                standalone_events=[dict(event_id="task")] if task else [],
                tool_events=[dict(type="tool_result", tool_call_id=a) for a in ack],
            )
        )

    def request(self, name, action):
        self.event("tool_call.begin", tool_call_id=name)
        return self.event(
            "tool_call.done", tool_call_id=name, call=dict(name="desktop_step", arguments=dict(action=action))
        )

    async def test_no_service_without_opt_in(self):
        with self.assertRaises(ValueError):
            async with session("text", print, approved=False):
                self.fail()

    def test_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "test"
            p.write_text("MODELBEST_API_KEY=placeholder\n")
            p.chmod(0o644)
            with self.assertRaises(ValueError):
                private_key(p)
            p.chmod(0o600)
            self.assertEqual(private_key(p), "placeholder")
            p.write_text(p.read_text() * 2)
            with self.assertRaises(ValueError):
                private_key(p)

    def test_unit(self):
        config = initialize("system", editor=True)["payload"]
        self.assertTrue(config["fc_duplex"])
        self.assertFalse(config["generate_audio"])
        for small, size in ((True, (800, 500)), (False, (1280, 800))):
            data = video_unit("abc", Image.new("RGB", (1280, 800)), small)["input"]
            self.assertEqual(bytes(64000), base64.b64decode(data["audio_base64"]))
            (only,) = data["video_frames"]
            self.assertEqual(size, Image.open(io.BytesIO(base64.b64decode(only))).size)

    def test_optional_private_route_settings(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "profile"
            config.write_text("MODELBEST_API_KEY=test\n")
            config.chmod(0o600)
            self.assertEqual(private_route(config), (None, None))
            prefix = "MODELBEST_INTERFACE=en0\nMODELBEST_IPV4="
            config.write_text(config.read_text() + prefix + "1.1.1.1\n")
            self.assertEqual(private_key(config), "test")
            self.assertEqual(private_route(config), ("en0", "1.1.1.1"))
            for text in (
                prefix + "127.0.0.1",
                prefix + "1.1.1.1\nMODELBEST_INTERFACE=en3",
                "MODELBEST_INTERFACE=en0",
                "MODELBEST_IPV4=1.1.1.1",
                prefix + "host",
            ):
                config.write_text(text)
                with self.assertRaises(ValueError):
                    private_route(config)

    def test_requires_commit_and_ack(self):
        self.start()
        self.assertIsNone(self.request("a", "press tab"))
        self.assertIsNone(self.request("b", "done"))
        call = self.event("unit.committed")
        self.assertEqual(call[:2], ("a", "press tab"))
        self.assertEqual(self.calls.rejected, ["b"])
        self.start()
        self.request("c", "press enter")
        self.assertIsNone(self.event("unit.committed"))
        self.start(ack=["a"])
        self.request("d", "done")
        self.assertEqual(self.event("unit.committed")[:2], ("d", "done"))

    def test_begin_across_units_and_ignored_reasoning(self):
        self.start()
        self.event("tool_call.begin", tool_call_id="a")
        self.event("think.end", full_text="untrusted")
        self.event("unit.committed")
        self.start()
        self.event(
            "tool_call.done",
            tool_call_id="a",
            call=dict(name="desktop_step", arguments=json.dumps(dict(action="click 10 44"))),
        )
        _, line, view = self.event("unit.committed")
        self.assertEqual(("click 10 44", 0), (line, view.frame))
        self.assertNotIn("untrusted", str(self.events))
        self.start(ack=["a"])
        with self.assertRaises(RuntimeError):
            self.request("a", "press tab")

    def test_no_preintent_or_spoken_actions(self):
        self.start(False)
        self.request("early", "press enter")
        self.assertIsNone(self.event("unit.committed"))
        self.start()
        self.event("spoken.end", reason="turn_eos", full_text="click 350 200")
        self.assertIsNone(self.event("unit.committed"))
        with self.assertRaises(RuntimeError):
            self.event("tool_call.done", tool_call_id="early")

    def test_malformed_or_partial(self):
        for wrong in (
            {"error": "partial"},
            dict(call=dict(name="desktop_step", arguments="[")),
            dict(call=dict(name="desktop_step", arguments=dict(action="done\npress enter"))),
            dict(call=dict(name="edit_text", arguments=dict(scope="field", save="yes", text="hi"))),
            dict(call=dict(name="finish_task", arguments=dict(status=None))),
        ):
            self.assertIsNone(action_of(wrong))
        self.start()
        self.request("a", "click 30 20")
        with self.assertRaises(RuntimeError):
            self.event("warning", code="not_allowed")
