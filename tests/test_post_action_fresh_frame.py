"""Regression tests for stale post-action screenshots (pause/play toggle loop)."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, Mock

from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _last_image_b64(messages: list[dict[str, Any]]) -> str:
    """Extract the last attached screenshot data-URL payload from the final user message."""
    content = messages[-1]["content"]
    assert isinstance(content, list), "expected multimodal user message with an image"
    for part in reversed(content):
        if isinstance(part, dict) and part.get("type") == "image_url":
            url = str(part["image_url"]["url"])
            return url.split(",", 1)[1]
    raise AssertionError("no image_url part attached")


def _prompt_text(messages: list[dict[str, Any]]) -> str:
    content = messages[-1]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))


class _ToggleLLM:
    """Fast model emits one `press space` then finishes after seeing the updated screenshot."""

    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms = 1.0
        self.fast_messages: list[list[dict[str, Any]]] = []
        self.reflect_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_messages.append(list(messages))
        if len(self.fast_messages) == 1:
            yield "press space\n"
        else:
            yield 'done "paused"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        return LLMCallResult(
            content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
            elapsed_ms=2.0,
        )

    async def aclose(self) -> None:
        return None


def test_settle_wait_overlaps_model_tail_but_still_checks_new_frame(tmp_path, monkeypatch):
    from skydive_agent.agent import runtime

    clock = Mock(wraps=time)
    clock.monotonic.return_value = 10.0
    scheduler = Mock(wraps=asyncio)
    scheduler.sleep = AsyncMock()
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.setattr(runtime, "asyncio", scheduler)
    executed = asyncio.Event()

    class StreamingModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            async for line in super().stream_fast_action(messages):
                yield line
                if line.startswith("press"):
                    await asyncio.wait_for(executed.wait(), timeout=1)
                    clock.monotonic.return_value += 0.3

    async def execute(cmd, frame):
        executed.set()
        return ActionResult(command=cmd, ok=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 200
    model = StreamingModel()
    updated = _jpeg((190, 100, 10))
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="overlap"),
        fresh_frame_provider=lambda seq: ScreenFrame(jpeg_bytes=updated, width=320, height=180, seq=seq),
    )
    result = asyncio.run(agent.submit_text("pause"))
    assert result["status"] == "completed"
    scheduler.sleep.assert_not_awaited()
    assert _last_image_b64(model.fast_messages[1]) == base64.b64encode(updated).decode("ascii")


def test_wait_pulls_a_new_frame_instead_of_reusing_pre_wait_cache(tmp_path):
    class WaitingModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            self.fast_messages.append(list(messages))
            yield 'wait 100\n' if len(self.fast_messages) == 1 else 'done "ready"\n'

    async def execute(cmd, frame):
        return ActionResult(command=cmd, ok=True)

    old = _jpeg((10, 10, 10))
    updated = _jpeg((240, 230, 60))
    model = WaitingModel()
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="wait-pull"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=old, width=320, height=180, seq=seq),
        fresh_frame_provider=lambda seq: ScreenFrame(jpeg_bytes=updated, width=320, height=180, seq=seq),
    )
    asyncio.run(agent.submit_text("wait"))
    assert _last_image_b64(model.fast_messages[1]) == base64.b64encode(updated).decode("ascii")


def test_window_guard_does_not_count_a_blocked_click_as_a_repeat(tmp_path):
    class RetryModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            self.fast_messages.append(list(messages))
            if len(self.fast_messages) == 1:
                yield 'click 120 95\ntype "stale input"\n'
            else:
                yield 'click 120 95\n'

    executed = []

    async def execute(cmd, frame):
        executed.append(cmd.raw)
        if len(executed) == 1:
            return ActionResult(command=cmd, ok=False, error="window_changed_reobserve")
        return ActionResult(command=cmd, ok=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    model = RetryModel()
    image = _jpeg((50, 80, 20))
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="reobserve"),
        fresh_frame_provider=lambda seq: ScreenFrame(jpeg_bytes=image, width=320, height=180, seq=seq),
    )
    asyncio.run(agent.submit_text("focus the field"))
    assert executed == ["click 120 95"] * 3
    assert "window_changed_reobserve" in _prompt_text(model.fast_messages[1])
    assert _last_image_b64(model.fast_messages[1]) == base64.b64encode(image).decode("ascii")
    assert model.reflect_calls == 1


def test_transition_uses_live_change_and_keeps_final_check(tmp_path):
    async def execute(cmd, frame):
        if cmd.verb == "press":
            asyncio.get_running_loop().call_soon(lambda: agent.push_live_stream_update(frame=make_frame(2)))
        return ActionResult(command=cmd, ok=True)

    def make_frame(seq):
        return ScreenFrame(jpeg_bytes=image, width=320, height=180, seq=seq)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.speculative_next_step = True
    cfg.agent.post_action_settle_ms = 5
    cfg.agent.active_stream_min_interval_s = 0.005
    model = _ToggleLLM()
    image = _jpeg((60, 120, 180))
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="transition"), state_probe=lambda: {},
        frame_provider=make_frame, fresh_frame_provider=make_frame,
    )
    result = asyncio.run(agent.submit_text("pause"))
    assert result["status"] == "completed"
    assert len(model.fast_messages) == 2
    assert "Local transition check: quiet" in _prompt_text(model.fast_messages[1])
    assert _last_image_b64(model.fast_messages[1]) == base64.b64encode(image).decode("ascii")
    assert model.reflect_calls == 1


def test_transition_deadline_speech_and_already_elapsed_model_tail(tmp_path):
    agent = SkyDiveRuntime(
        AppConfig(vad=VADConfig(backend="energy")), llm=_ToggleLLM(), asr=MockASR(),
        history=HistoryStore(tmp_path, session_id="bounded-transition"),
    )

    async def observe():
        assert await agent._settle_transition(time.monotonic() - 5, "open_url") == "deadline"
        assert await agent._settle_transition(time.monotonic() - 5, "click") == "no_motion"
        pending = asyncio.create_task(agent._settle_transition(time.monotonic(), "open_app"))
        await asyncio.sleep(0)
        agent.push_live_stream_update(speech="stop")
        assert await pending == "interrupted"

    asyncio.run(observe())


def test_capture_overlaps_stream_tail_and_discards_superseded_frame(tmp_path):
    prepared = asyncio.Event()
    first = _jpeg((150, 0, 0))
    newer = _jpeg((0, 190, 0))
    pulls = []

    class TailModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            self.fast_messages.append(list(messages))
            if len(self.fast_messages) == 1:
                yield 'click 45 90\n'
                await asyncio.wait_for(prepared.wait(), timeout=1)
                agent.push_live_stream_update(frame=ScreenFrame(newer, 320, 180, seq=20))
            else:
                yield 'done "changed"\n'

    async def capture(seq):
        pulls.append(seq)
        prepared.set()
        return ScreenFrame(first if len(pulls) == 1 else newer, 320, 180, seq=seq)

    async def execute(cmd, frame):
        return ActionResult(cmd)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.speculative_next_step = True
    cfg.agent.post_action_settle_ms = 1
    model = TailModel()
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="prefetch"), state_probe=lambda: {},
        frame_provider=lambda seq: ScreenFrame(first, 320, 180, seq=seq), fresh_frame_provider=capture,
    )
    result = asyncio.run(agent.submit_text("next"))
    assert result["status"] == "completed"
    assert len(pulls) == 2
    assert agent.latest_frame.jpeg_bytes == newer
    assert model.reflect_calls == 1


def test_model_timeout_is_not_reported_as_user_stop(tmp_path):
    class TimeoutModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            yield ""
            raise TimeoutError()

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.debug_trace_window = True
    agent = SkyDiveRuntime(cfg, llm=TimeoutModel(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="timeout"))
    result = asyncio.run(agent.submit_text("check"))
    assert result["status"] == "error" and result["error"] == "TimeoutError"
    assert "interrupted by user" not in agent.history.history_path.read_text()
    last = json.loads(agent.debug_trace_path.read_text().splitlines()[-1])
    assert last["kind"] == "task" and last["status"] == "error" and last["duration_ms"] is not None


def test_display_mismatch_stops_queued_actions_and_model_retries(tmp_path):
    class BatchModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            self.fast_messages.append(list(messages))
            yield 'click 100 100\ntype "wrong window"\n'

    executed = []

    async def execute(cmd, frame):
        executed.append(cmd.verb)
        return ActionResult(command=cmd, ok=False, error="target_display_changed")

    model = BatchModel()
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.auto_capture_screen = False
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="wrong-display"),
    )
    result = asyncio.run(agent.submit_text("type into the field"))
    assert result["status"] == "stopped"
    assert executed == ["click"]
    assert len(model.fast_messages) == 1
    assert model.reflect_calls == 0


def test_first_blocked_image_paste_replans_before_another_action(tmp_path):
    class PasteModel(_ToggleLLM):
        async def stream_fast_action(self, messages):
            self.fast_messages.append(list(messages))
            yield 'hotkey CMD+V\nhotkey CMD+Z\n'

        async def reflect_low_thinking(self, messages):
            assert "Paste blocked before execution" in _prompt_text(messages)
            assert "Do not undo" in _prompt_text(messages)
            return await super().reflect_low_thinking(messages)

    executed = []

    async def execute(cmd, frame):
        executed.append(cmd.raw)
        return ActionResult(command=cmd, ok=False, error="clipboard_missing_bitmap")

    model = PasteModel()
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.auto_capture_screen = False
    cfg.agent.post_action_settle_ms = 0
    agent = SkyDiveRuntime(
        cfg, llm=model, asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="image-transfer"),
    )
    asyncio.run(agent.submit_text("insert the photo"))
    assert executed == ["hotkey CMD+V"]
    assert len(model.fast_messages) == model.reflect_calls == 1


def test_post_action_capture_waits_for_fresh_frame_instead_of_reusing_stale_cache(tmp_path):
    old_jpg = _jpeg((20, 30, 40))
    new_jpg = _jpeg((230, 180, 40))
    old_ts = time.time() - 1.0
    release_at = {"t": 0.0}

    def provider(seq: int) -> ScreenFrame:
        # Simulates a cached ScreenCaptureKit "latest frame": the same old bytes/timestamp are returned
        # until the throttled stream catches up, after which a genuinely fresh frame becomes available.
        if release_at["t"] > 0 and time.monotonic() >= release_at["t"]:
            return ScreenFrame(jpeg_bytes=new_jpg, width=320, height=180, seq=seq, ts=time.time())
        return ScreenFrame(jpeg_bytes=old_jpg, width=320, height=180, seq=seq, ts=old_ts)

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        if cmd.verb == "press":
            # Action succeeded immediately, but the screen stream lags ~120ms behind it.
            release_at["t"] = time.monotonic() + 0.12
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.post_action_fresh_timeout_ms = 600
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="fresh-wait"),
        frame_provider=provider,
    )

    t0 = time.monotonic()
    res = asyncio.run(rt.submit_text("暂停视频", wait=True))
    elapsed = time.monotonic() - t0

    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    # The second fast step must see the fresh paused frame, never the stale pre-action frame.
    shown_b64 = _last_image_b64(llm.fast_messages[1])
    assert shown_b64 == base64.b64encode(new_jpg).decode("ascii")
    assert shown_b64 != base64.b64encode(old_jpg).decode("ascii")
    assert "could NOT be confirmed as fresh" not in _prompt_text(llm.fast_messages[1])
    # It waited for the fresh frame (>=120ms) without hitting the timeout fallback.
    assert elapsed >= 0.12
    assert elapsed < 1.5


def test_post_action_capture_timeout_fallback_warns_model_not_to_retry_toggle(tmp_path):
    old_jpg = _jpeg((15, 25, 35))
    old_ts = time.time() - 2.0

    def provider(seq: int) -> ScreenFrame:
        return ScreenFrame(jpeg_bytes=old_jpg, width=320, height=180, seq=seq, ts=old_ts)

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.post_action_fresh_timeout_ms = 80
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="fresh-timeout"),
        frame_provider=provider,
    )

    t0 = time.monotonic()
    res = asyncio.run(rt.submit_text("暂停视频", wait=True))
    elapsed = time.monotonic() - t0

    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    second_prompt = _prompt_text(llm.fast_messages[1])
    # Fallback frame is still attached, but the model is explicitly warned that it may predate the action.
    assert "could NOT be confirmed as fresh" in second_prompt
    assert "press space" in second_prompt
    assert elapsed >= 0.08
    assert elapsed < 1.5


def test_app_session_requests_on_demand_fresh_frame_after_action(tmp_path):
    old_jpg = _jpeg((10, 10, 10))
    new_jpg = _jpeg((240, 230, 60))

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.post_action_settle_ms = 0
    llm = _ToggleLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=HistoryStore(tmp_path, session_id="ff-base"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "c1",
                "ts": 0.0,
                "data": {
                    "client": "Skydive-Agent.app/0.3",
                    "displays": [{"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0, "origin": [0, 0]}],
                    "modes": ["drive", "dry-run"],
                    "mode": "drive",
                    "drive_consent": True,
                    "capabilities": ["fresh_frame"],
                },
            })
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["type"] == "computer.label.updated"

            # Initial cached ScreenCaptureKit frame (playing video).
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + old_jpg)
            ws.send_json({"type": "input.text.append", "id": "t1", "ts": 0.2, "data": {"text": "暂停视频"}})

            fresh_request_seen = False
            confirmed_display = None
            for _ in range(80):
                ev = ws.receive_json()
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                elif ev["type"] == "media.frame.request":
                    fresh_request_seen = True
                    req_id = ev["data"]["request_id"]
                    # App answers with a freshly captured paused frame.
                    ws.send_bytes(MEDIA_HEADER.pack(1, 0.4, 9) + new_jpg)
                    ws.send_json({
                        "type": "media.frame.result",
                        "id": "fr_result",
                        "ts": 0.41,
                        "data": {"request_id": req_id, "ok": True, "seq": 9, "display": 3},
                    })
                elif ev["type"] == "frame.confirmed":
                    confirmed_display = ev["data"]["display"]
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert fresh_request_seen
            assert confirmed_display == 3
            assert len(llm.fast_messages) == 2
            shown_b64 = _last_image_b64(llm.fast_messages[1])
            assert shown_b64 == base64.b64encode(new_jpg).decode("ascii")
            assert "could NOT be confirmed as fresh" not in _prompt_text(llm.fast_messages[1])


def test_post_action_frame_preserved_when_newer_motion_frames_arrive(tmp_path):
    """When live motion frames stream in right after `pending_fast_frame`, both the immediate
    post-action frame AND newer motion frames must be attached in chronological order."""
    init_jpg = _jpeg((10, 20, 30))
    post_click_jpg = _jpeg((220, 180, 20))
    later_motion_jpg = _jpeg((40, 210, 90))

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = False
    cfg.agent.auto_capture_screen = False
    cfg.agent.post_action_settle_ms = 0
    llm = _ToggleLLM()
    rt_holder: dict[str, SkyDiveRuntime] = {}

    def fresh_prov(seq: int) -> ScreenFrame:
        fr = ScreenFrame(jpeg_bytes=post_click_jpg, width=320, height=180, seq=seq, ts=time.time())
        # Simulate a fast animation frame arriving immediately after the post-action confirmation capture
        later = ScreenFrame(jpeg_bytes=later_motion_jpg, width=320, height=180, seq=seq + 100, ts=fr.ts + 0.05)
        rt_holder["rt"].push_live_stream_update(frame=later, change_ratio=0.25)
        return fr

    async def execute(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="motion-preserve"),
        fresh_frame_provider=fresh_prov,
    )
    rt_holder["rt"] = rt
    rt.update_frame(init_jpg, 320, 180)

    res = asyncio.run(rt.submit_text("点击开始", wait=True))
    assert res["status"] == "completed"
    assert len(llm.fast_messages) == 2
    img_parts = [p for p in llm.fast_messages[1][-1]["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
    assert len(img_parts) == 2, f"Expected both post-click frame and newer motion frame, got {len(img_parts)}"
    assert "Motion sequence attached (2 chronological frames" in _prompt_text(llm.fast_messages[1])

