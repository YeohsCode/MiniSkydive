import asyncio
import io
import json
import time

import pytest
from PIL import Image

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.agent.stages import STAGE_LIMIT, StageItem, StageParser
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


def fill(position, text):
    return 'STAGE ' + json.dumps({"op": "fill", "app": "Editor", "x": 40, "y": position, "before": "", "text": text})


def image(seq):
    buffer = io.BytesIO()
    Image.new("RGB", (320, 200), (seq * 15 % 255, 60, 20)).save(buffer, format="JPEG")
    return ScreenFrame(buffer.getvalue(), 320, 200, seq=seq)


class Desktop:
    supports_field_edit = True
    stage_window = "editor-1"

    def __init__(self):
        self.executed = []
        self.first_frame = asyncio.Event()
        self.pulls = 0
        self.failure = None

    async def execute_stage_item(self, stage, item, frame):
        self.executed.append((item.command.args["y"], frame.seq))
        return ActionResult(item.command, ok=not self.failure, error=self.failure)

    async def execute(self, cmd, frame):
        self.executed.append(cmd.verb)
        return ActionResult(cmd)

    async def capture(self, seq):
        self.pulls += 1
        self.first_frame.set()
        return image(seq)


class Model:
    last_usage = {}
    last_ttft_ms = 3.0

    def __init__(self, lines):
        self.lines = lines
        self.requests = []
        self.checks = []

    async def stream_fast_action(self, messages):
        self.requests.append(messages)
        if len(self.requests) == 1:
            for line in self.lines:
                yield line + "\n"
        else:
            yield 'done "checked"\n'

    async def reflect_low_thinking(self, messages):
        self.checks.append(messages)
        blocked = "Stage stopped:" in str(messages[-1])
        return LLMCallResult(content=json.dumps({
            "task_completed": not blocked, "should_continue": blocked,
            "next_action_plan": "Check updated display" if blocked else "",
        }), elapsed_ms=1)


def runtime(tmp_path, model, desktop):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.guarded_action_stages = True
    cfg.agent.speculative_next_step = True
    cfg.agent.debug_trace_window = True
    cfg.agent.fast_burst_max_steps = 1
    cfg.agent.max_steps_per_task = 4
    return SkyDiveRuntime(cfg, llm=model, executor=desktop, asr=MockASR(),
                          history=HistoryStore(tmp_path, session_id="stages"),
                          frame_provider=image, fresh_frame_provider=desktop.capture)


def test_stream_first_action_before_second_line_and_verify_final_screen(tmp_path):
    desktop = Desktop()

    class StreamingModel(Model):
        async def stream_fast_action(self, messages):
            if not self.requests:
                self.requests.append(messages)
                yield "STA"
                yield fill(20, "Title")[3:] + "\n"
                await asyncio.wait_for(desktop.first_frame.wait(), 1)
                assert desktop.executed == [(20, 1)]
                yield fill(80, "Subtitle")
            else:
                async for delta in super().stream_fast_action(messages):
                    yield delta

    model = StreamingModel([])
    agent = runtime(tmp_path, model, desktop)
    result = asyncio.run(agent.submit_text("fill the visible fields"))
    assert result["status"] == "completed"
    assert desktop.executed == [(20, 1), (80, 2), "done"]
    assert len(result["steps"][0]["actions"]) == 2
    assert len(model.requests) == 2 and len(model.checks) == 1
    assert desktop.pulls == 3
    assert "GUARDED_STAGE" in str(model.requests[0][-1])
    assert "CANDIDATE:" not in str(model.requests[0])
    content = model.requests[1][-1]["content"]
    assert [part["image_url"]["url"] for part in content if part["type"] == "image_url"] == [
        image(seq).data_url() for seq in (2, 3)
    ]
    assert image(4).data_url() in str(model.checks[0][-1])


def test_verify_requests_one_main_model_review_with_ordered_evidence(tmp_path):
    desktop = Desktop()
    model = Model([fill(20, "Title"), fill(80, "Subtitle"), "VERIFY"])
    agent = runtime(tmp_path, model, desktop)
    result = asyncio.run(agent.submit_text("edit"))
    assert result["status"] == "completed"
    assert desktop.executed == [(20, 1), (80, 2)]
    assert len(model.requests) == len(model.checks) == 1
    content = model.checks[0][-1]["content"]
    assert [part["image_url"]["url"] for part in content if part["type"] == "image_url"] == [
        image(seq).data_url() for seq in (2, 3, 4)
    ]


def test_guarded_stage_reports_clipboard_format_not_contents_or_generation(tmp_path, monkeypatch):
    metadata = iter([(327601, "text"), (327605, "image")])
    monkeypatch.setattr("skydive_agent.agent.runtime.clipboard_metadata", lambda: next(metadata))
    model = Model(["click 20 30"])
    agent = runtime(tmp_path, model, Desktop())
    asyncio.run(agent.submit_text("copy an image"))
    assert "Clipboard type: text" not in str(model.requests[0][-1])
    assert "Clipboard type: image; changed since last decision: True" in str(model.requests[1][-1])
    assert "327605" not in str(model.requests[1][-1])


def test_no_final_success_when_reviewer_rejects_a_stage(tmp_path):
    class Reviewer(Model):
        async def reflect_low_thinking(self, messages):
            return LLMCallResult(content=json.dumps({
                "task_completed": False, "should_continue": False, "next_action_plan": "Needs clarification",
            }), elapsed_ms=1)

    agent = runtime(tmp_path, Reviewer([fill(20, "Title"), "VERIFY"]), Desktop())
    assert asyncio.run(agent.submit_text("edit"))["status"] == "paused"


@pytest.mark.parametrize("case", ["unverified", "malformed", "unsafe", "repeated", "mixed", "old_frame", "new_window", "speech"])
def test_invalidated_tail_never_runs_or_leaks_into_history(tmp_path, case):
    desktop = Desktop()
    first = fill(20, "First")
    middle = {"malformed": "STAGE {", "unsafe": 'STAGE {"op":"submit"}',
              "mixed": "press ENTER", "repeated": first}.get(case)
    model = Model([first] + ([middle] if middle else []) + [fill(80, "must-not-run")])
    capture = desktop.capture

    async def change(seq):
        frame = await capture(seq)
        if desktop.pulls == 1:
            if case == "old_frame":
                return ScreenFrame(frame.jpeg_bytes, 320, 200, seq=seq, ts=time.time() - 5)
            if case == "new_window":
                desktop.stage_window = "other"
            if case == "speech":
                agent.set_soft_pause(True)
                agent.set_soft_pause(False)
        return frame

    desktop.capture = change
    if case == "unverified":
        desktop.failure = "stage_effect_unverified"
    agent = runtime(tmp_path, model, desktop)
    result = asyncio.run(agent.submit_text("edit"))
    assert result["status"] == "completed"
    assert desktop.executed == [(20, 1), "done"]
    assert "Stage stopped:" in str(model.checks[0][-1])
    assert "must-not-run" not in str(agent.memory.messages())
    assert len(model.checks) == 2


def test_stage_rejects_more_than_limit_and_plain_chains(tmp_path):
    desktop = Desktop()
    model = Model([fill(20 + 10 * index, "item") for index in range(STAGE_LIMIT + 2)])
    agent = runtime(tmp_path, model, desktop)
    asyncio.run(agent.submit_text("edit"))
    assert len(desktop.executed) == STAGE_LIMIT + 1
    assert "Stage stopped:" in str(model.checks[0][-1])
    desktop = Desktop()
    model = Model(["click 20 30", 'type "wrong"', 'done "unverified"'])
    agent = runtime(tmp_path / "plain", model, desktop)
    asyncio.run(agent.submit_text("edit"))
    assert desktop.executed == ["click", "done"]
    assert "unconditional_chain_rejected" in str(model.checks[0][-1])


def test_missing_final_evidence_pauses_instead_of_declaring_success(tmp_path):
    desktop = Desktop()
    model = Model([fill(20, "Title")])
    agent = runtime(tmp_path, model, desktop)
    capture = desktop.capture

    async def missing(seq):
        if desktop.pulls:
            desktop.stage_window = None
            return None
        return await capture(seq)

    agent._fresh_frame_provider = missing
    result = asyncio.run(agent.submit_text("edit"))
    assert result["status"] == "paused" and not model.checks


def test_stop_cancels_an_inflight_stage(tmp_path):
    desktop = Desktop()

    class PausingModel(Model):
        async def stream_fast_action(self, messages):
            yield fill(20, "one") + "\n"
            await asyncio.Event().wait()
            yield fill(80, "two") + "\n"

    async def run():
        agent = runtime(tmp_path, PausingModel([]), desktop)
        await agent.submit_text("edit", wait=False)
        await asyncio.wait_for(desktop.first_frame.wait(), 1)
        await agent.stop_current()
        assert agent.is_idle and desktop.executed == [(20, 1)]

    asyncio.run(run())


def test_guard_failure_cancels_stalled_generation_and_blocks_false_completion(tmp_path):
    desktop = Desktop()
    desktop.failure = "stage_target_unverified"
    closed = asyncio.Event()

    class StalledModel(Model):
        async def stream_fast_action(self, messages):
            try:
                yield fill(20, "first") + "\n"
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def reflect_low_thinking(self, messages):
            assert closed.is_set()
            return LLMCallResult(content='{"task_completed":true,"should_continue":false}', elapsed_ms=1)

    async def run():
        agent = runtime(tmp_path, StalledModel([]), desktop)
        return await asyncio.wait_for(agent.submit_text("edit"), timeout=2)

    result = asyncio.run(run())
    assert result["status"] == "paused"
    assert not result["steps"][0]["reflection"]["task_completed"]
    assert desktop.executed == [(20, 1)]


def test_strict_stage_protocol_and_switch(monkeypatch):
    assert not AppConfig().agent.guarded_action_stages
    monkeypatch.setenv("SKYDIVE_GUARDED_ACTION_STAGES", "true")
    assert load_config().agent.guarded_action_stages
    for line in [fill(10, " "), fill(20, "text").replace('"x": 40', '"x": true'),
                 'STAGE {"op":"click"}', fill(10, "ok")[:-1] + ',"skip_check":true}',
                 fill(10, "ok")[:-1] + ',"x":9}']:
        assert not StageItem.parse(line)
    parser = StageParser()
    assert parser.feed('STAGE {"op":"select","app":"Editor","before":"Tab","x":8,"y":20}\n')[0].verb == "click"
    assert parser.feed('done "premature"\n')[0].verb == "invalid_stage"
