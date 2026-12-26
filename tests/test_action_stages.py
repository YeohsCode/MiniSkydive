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
    last_ttft_ms = 3.0

    def __init__(self, lines):
        self.last_usage = {}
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


def batch_runtime(tmp_path, model, desktop, guard=None, *, limit=3, speculation=False, stages=False, review=False):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.guarded_action_stages = stages
    cfg.agent.speculative_next_step = speculation
    cfg.agent.batch_actions_max = limit
    cfg.agent.single_action_review = review
    cfg.agent.max_steps_per_task = 3
    cfg.agent.fast_burst_max_steps = 1
    agent = SkyDiveRuntime(
        cfg, llm=model, executor=desktop, asr=MockASR(), history=HistoryStore(tmp_path),
        frame_provider=image, fresh_frame_provider=desktop.capture, batch_guard=guard,
        state_probe=dict,
    )
    agent._check_permissions = dict
    return agent


def test_batch_needs_a_guard_and_reports_only_supported_capabilities(tmp_path):
    desktop = Desktop()
    model = Model(['click 11 40', 'type "never sent"'])
    agent = batch_runtime(tmp_path, model, desktop)
    assert agent.status()["batch_actions_max"] == 0 and not agent.status()["batch_guard_active"]
    assert "GUARDED_BATCH" not in agent.memory.system_prompt
    assert "click_ax" not in agent.memory.system_prompt
    assert not agent._fact_provider
    asyncio.run(agent.submit_text("edit"))
    assert desktop.executed == ["click", "done"]
    assert "batch_guard_unavailable" in str(model.checks[0])
    assert "never sent" not in agent.history.history_path.read_text()
    assert "never sent" not in str(agent.memory.messages())


@pytest.mark.parametrize("speculation", [False, True])
def test_incomplete_paste_cannot_dispatch_or_enter_history(tmp_path, speculation):
    desktop = Desktop()
    model = Model(['move 25 40', 'type "uncommitted suffix', 'click 29 73', 'CANDIDATE: {"id":"bad"}'])
    agent = batch_runtime(tmp_path, model, desktop, limit=0, speculation=speculation)
    events = []
    agent.on_event(events.append)
    asyncio.run(agent.submit_text("edit"))
    assert desktop.executed[0] == "move"
    assert not {"type", "click"} & set(desktop.executed)
    assert [e.data["reason"] for e in events if e.type == "action.drop"] == ["malformed_quoted_text"]
    for material in (agent.history.history_path.read_text(), str(agent.memory.messages())):
        assert "uncommitted suffix" not in material and "click 29 73" not in material
        assert "move 25 40" in material


def test_guarded_inputs_have_one_scheduler_and_a_real_limit(tmp_path):
    desktop = Desktop()
    calls = []

    def guard(cmd, count, results):
        calls.append((cmd.verb, count, results[-1].command.verb))
        assert agent._spec_scheduler is None
        results.clear()  # A callback may not remove an action from the real history.

    model = Model(['click 11 40', 'type "one"', 'type "overflow"'])
    agent = batch_runtime(tmp_path, model, desktop, guard, limit=2, speculation=True)
    assert agent.status()["batch_actions_max"] == 2 and agent.status()["batch_guard_active"]
    assert not agent._fact_provider
    asyncio.run(agent.submit_text("edit"))
    assert calls == [("type", 1, "click")]
    assert desktop.executed == ["click", "type", "done"]
    assert "batch_limit" in str(model.checks[0])
    assert "overflow" not in str(agent.memory.messages())
    assert "click 11 40" in agent.history.history_path.read_text()


def test_native_stage_takes_precedence_over_batch(tmp_path):
    desktop = Desktop()
    model = Model([fill(40, "hello"), "VERIFY"])
    agent = batch_runtime(tmp_path, model, desktop, lambda *_: "wrong_guard", speculation=True, stages=True)
    assert agent.status()["guarded_action_stages"] and not agent.status()["batch_guard_active"]
    assert "GUARDED MULTI-STEP MODE" not in agent.memory.system_prompt
    assert asyncio.run(agent.submit_text("edit"))["status"] == "completed"
    assert desktop.executed == [(40, 1)]


@pytest.mark.parametrize("failure", ["dialog", "exception", "pause", "timeout", "emit", "invalid"])
def test_batch_cancels_stalled_generation_and_rejects_false_completion(tmp_path, failure):
    desktop = Desktop()
    closed = asyncio.Event()
    reasons = []

    class StalledModel(Model):
        async def stream_fast_action(self, messages):
            try:
                yield 'click 11 40\ntype "never sent"\n'
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def reflect_low_thinking(self, messages):
            assert closed.is_set()
            self.checks.append(messages)
            return LLMCallResult(content='{"task_completed":true,"should_continue":false}', elapsed_ms=1)

    async def guard(*_):
        if failure == "exception":
            raise ValueError("private error path")
        if failure == "pause":
            agent.set_soft_pause(True)
            await asyncio.sleep(0)
            agent.set_soft_pause(False)
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "invalid":
            return False
        if failure == "dialog":
            return "new_dialog"
        return None

    async def watch(ev):
        if ev.type == "batch.interrupted":
            reasons.append(ev.data["reason"])
        elif failure == "emit" and ev.type == "action.emit" and ev.data["verb"] == "type":
            agent.set_soft_pause(True)
            agent.set_soft_pause(False)

    model = StalledModel([])
    agent = batch_runtime(tmp_path, model, desktop, guard)
    agent.cfg.agent.post_action_fresh_timeout_ms = 50
    agent.on_event(watch)

    async def run():
        return await asyncio.wait_for(agent.submit_text("edit"), timeout=2)

    assert asyncio.run(run())["status"] == "paused"
    assert desktop.executed == ["click"]
    assert reasons == [{"dialog": "new_dialog", "exception": "batch_guard_error:ValueError",
                        "pause": "intent_changed", "timeout": "batch_guard_timeout",
                        "emit": "intent_changed", "invalid": "invalid_guard_response"}[failure]]
    assert reasons[0] in str(model.checks[0])
    assert json.loads(agent.memory.messages()[-1]["content"])["task_completed"] is False
    assert "never sent" not in str(agent.memory.messages())
    assert "never sent" not in agent.history.history_path.read_text()


@pytest.mark.parametrize("last", ['done "success"', 'done', 'say "success"', "noop", "escalate"])
def test_unverified_batch_cannot_claim_completion(tmp_path, last):
    desktop = Desktop()
    model = Model(["click 11 40", last])
    agent = batch_runtime(tmp_path, model, desktop, lambda *_: None)
    asyncio.run(agent.submit_text("edit"))
    assert desktop.executed == ["click", "done"]
    assert "separate_turn_required" in str(model.checks[0])
    assert 'done "success"' not in str(agent.memory.messages())


@pytest.mark.parametrize("lines", [['say "ok"', 'done'], ['pen 1 2 3 4', 'pen 5 6 7 8', 'done']])
def test_overlay_and_speech_are_still_streamed(tmp_path, lines):
    desktop = Desktop()
    model = Model(lines)
    agent = batch_runtime(tmp_path, model, desktop)
    asyncio.run(agent.submit_text("mark"))
    assert desktop.executed == [line.split()[0] for line in lines]


def test_blocking_guard_cannot_delay_intent_or_mutate_real_input():
    import threading

    from skydive_agent.agent.batches import BatchTurn
    from skydive_agent.types import ActionCommand

    release = threading.Event()
    timed_out = []
    prior = ActionResult(ActionCommand("click", {"x": 1}, "click 1 2"))
    cmd = ActionCommand("type", {"text": "keep"}, 'type "keep"')

    def guard(proposed, _, history):
        proposed.args["text"] = "changed"
        history[0].command.args["x"] = 99
        if not release.wait(1):
            timed_out.append(True)

    async def run():
        try:
            return await BatchTurn(2, guard, .05).check_next(cmd, [prior])
        finally:
            release.set()

    assert asyncio.run(run()) == "batch_guard_timeout"
    assert timed_out == []
    assert cmd.args["text"] == "keep" and prior.command.args["x"] == 1


@pytest.mark.parametrize("native", [False, True])
def test_final_input_can_request_review_but_never_marks_done(tmp_path, native):
    desktop = Desktop()
    model = Model(["hotkey CMD+S", "VERIFY"])
    agent = batch_runtime(tmp_path, model, desktop, stages=native, speculation=native, review=True, limit=0)
    agent.cfg.agent.fast_burst_max_steps = 12
    events = []
    agent.on_event(lambda ev: events.append(ev.type))
    result = asyncio.run(agent.submit_text("save"))
    assert result["status"] == "completed"
    assert desktop.executed == ["hotkey"]
    assert len(model.requests) == len(model.checks) == 1
    assert events.index("action.result") < events.index("review.requested") < events.index("reflection.started")
    assert "append VERIFY" in str(model.requests[0][-1])
    assert "Verify the entire goal" in str(model.checks[0][-1])
    assert image(3 if native else 2).data_url() in str(model.checks[0][-1])


def test_single_review_is_opt_in_and_never_advertised_for_speculation_or_multi_action(tmp_path):
    assert not load_config().agent.single_action_review
    assert not batch_runtime(tmp_path, Model([]), Desktop(), lambda *_: None, review=True).status()["single_action_review"]
    assert not batch_runtime(tmp_path, Model([]), Desktop(), speculation=True, review=True).status()["single_action_review"]
    model = Model(["hotkey CMD+S", "VERIFY"])
    desktop = Desktop()
    agent = batch_runtime(tmp_path, model, desktop)
    agent.cfg.agent.fast_burst_max_steps = 12
    asyncio.run(agent.submit_text("save"))
    assert desktop.executed == ["hotkey", "done"]
    assert "append VERIFY" not in str(model.requests[0][-1])


@pytest.mark.parametrize("case", [
    "refused", "stale", "future", "interrupted", "changed_during_review", "trailing", "duplicate", "failed", "simulated",
    "different_window",
])
def test_single_review_cannot_bypass_visual_or_intent_checks(tmp_path, case):
    class StrictModel(Model):
        async def reflect_low_thinking(self, messages):
            self.checks.append(messages)
            if case == "changed_during_review":
                agent.set_soft_pause(True)
                agent.set_soft_pause(False)
            if case == "different_window":
                desktop.stage_window = "other"
            return LLMCallResult(content=json.dumps({
                "task_completed": case != "refused", "should_continue": False,
            }), elapsed_ms=1)

    class StrictDesktop(Desktop):
        async def execute(self, cmd, frame):
            self.executed.append(cmd.verb)
            return ActionResult(cmd, ok=case != "failed", simulated=case == "simulated")

        async def capture(self, seq):
            if case == "interrupted":
                agent.set_soft_pause(True)
                agent.set_soft_pause(False)
            if case in {"stale", "future"}:
                return ScreenFrame(image(seq).jpeg_bytes, 320, 200, seq=seq,
                                   ts=time.time() + (10 if case == "future" else -10))
            return image(seq)

    desktop = StrictDesktop()
    tail = {"trailing": ['type "never sent"'], "duplicate": ["VERIFY"]}.get(case, [])
    model = StrictModel(["hotkey CMD+S", "VERIFY", *tail])
    agent = batch_runtime(tmp_path, model, desktop, review=True)
    if case in {"stale", "future"}:
        agent._frame_provider = lambda seq: image(seq) if seq == 1 else None
        agent.cfg.agent.post_action_fresh_timeout_ms = 20
    agent.cfg.agent.fast_burst_max_steps = 12
    result = asyncio.run(agent.submit_text("save"))
    assert result["status"] == "paused"
    assert desktop.executed == ["hotkey"]
    if case in {"stale", "future"}:
        assert not model.checks
        return
    assert len(model.checks) == 1
    assert "never sent" not in str(agent.memory.messages())
    assert not json.loads(agent.memory.messages()[-1]["content"])["task_completed"]


def test_single_marker_must_follow_one_valid_command():
    parser = StageParser(allow_stages=False, single_review=True)
    assert parser.feed("hotkey CMD+S\nVER")[0].verb == "hotkey"
    assert not parser.verify and not parser.feed("IFY")
    assert not parser.flush() and parser.verify
    for line in ("", "wait 50", "noop", 'say "hi"', "done", "invalid", "pen 1 2 3 4", fill(10, "text")):
        parser = StageParser(allow_stages=False, single_review=True)
        parser.feed(line + "\nVERIFY\n")
        assert parser.rejected and not parser.verify


def test_missing_remote_frame_never_drives_or_substitutes_host(tmp_path):
    desktop = Desktop()
    model = Model(["hotkey CMD+S", "VERIFY"])
    agent = batch_runtime(tmp_path, model, desktop, review=True)
    agent.cfg.agent.auto_capture_screen = True
    agent.cfg.agent.post_action_fresh_timeout_ms = 5
    agent._frame_provider = agent._fresh_frame_provider = lambda seq: None
    agent._capture_native_screen = lambda **kwargs: pytest.fail("unexpected host capture")
    result = asyncio.run(agent.submit_text("save"))
    assert result["status"] == "paused" and not desktop.executed and not model.checks
    with pytest.raises(RuntimeError, match="No frame"):
        agent.capture_now()
    frame, fresh = asyncio.run(agent._capture_post_action_frame("check", fresh_after=time.time()))
    assert frame is None and not fresh


@pytest.mark.parametrize("answer", ['escalate "need a plan"', 'done "looks complete"'])
def test_non_input_handoff_uses_latest_video_without_a_second_capture(tmp_path, answer):
    desktop = Desktop()
    model = Model([answer])
    agent = batch_runtime(tmp_path, model, desktop)
    agent.cfg.agent.reflect_mode = "always"
    delivered = []

    def latest():
        delivered.append(image(9))
        return delivered[-1]

    agent._latest_video_frame = latest
    events = []
    agent.on_event(lambda e: events.append(e.type))
    asyncio.run(agent.submit_text("inspect the display"))
    assert len(delivered) == 1 and desktop.pulls == 0
    assert delivered[0].data_url() in str(model.checks[0][-1])
    assert events.index("reflection.video_update") < events.index("reflection.started")


@pytest.mark.parametrize("mode", ["same", "empty", "older", "future", "raised"])
def test_unavailable_video_never_replaces_the_last_real_view(tmp_path, mode):
    agent = batch_runtime(tmp_path, Model([]), Desktop())
    original = image(2)
    agent._latest_frame = original

    def latest():
        if mode == "empty":
            return None
        if mode == "raised":
            raise OSError("feed disconnected")
        second = image(2 if mode == "same" else 4)
        ts = {"older": original.ts - 2, "future": original.ts + 3600}.get(mode, time.time())
        return ScreenFrame(second.jpeg_bytes, second.width, second.height, 8, ts)

    agent._latest_video_frame = latest
    assert agent._review_video_update(3) is None
    assert agent._latest_frame is original


def test_input_review_preserves_its_fresh_action_evidence(tmp_path):
    desktop = Desktop()
    model = Model(["press enter", "VERIFY"])
    agent = batch_runtime(tmp_path, model, desktop, review=True)
    extra = []
    agent._latest_video_frame = lambda: extra.append("unexpected")
    asyncio.run(agent.submit_text("inspect the button"))
    assert desktop.pulls == 1 and not extra
    assert image(2).data_url() in str(model.checks[0][-1])
