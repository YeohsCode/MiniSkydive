import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from skydive_agent.actions.display_target import StageControl, TextFocus, Window
from skydive_agent.actions import display_target
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.api import skydive_session
from skydive_agent.agent.stages import ActionStage, StageItem
from skydive_agent.config import AppConfig
from skydive_agent.types import ScreenFrame


def test_desktop_fact_tracker_reports_only_new_non_temp_files(tmp_path):
    from skydive_agent.actions.desktop_facts import DesktopFactTracker

    old = tmp_path / "before.pdf"
    old.write_bytes(b"old")
    tracker = DesktopFactTracker(watch_dirs=(tmp_path,))
    tracker.reset(started_at=time.time() + 2.0)
    assert tracker.recent_new_files() == []

    tracker.reset(started_at=time.time() - 0.5)
    part = tmp_path / "downloading.crdownload"
    part.write_bytes(b"partial")
    fresh = tmp_path / "report.csv"
    fresh.write_bytes(b"a,b\n1,2\n")
    names = [p for p, _ in tracker.recent_new_files()]
    assert any(p.endswith("report.csv") for p in names)
    assert not any(p.endswith(".crdownload") for p in names)


def test_parse_click_ax_command():
    cmd = parse_action_line('click_ax "Save"')
    assert cmd is not None and cmd.verb == "click_ax" and cmd.args["text"] == "Save"
    noisy = parse_action_line('click_ax "Create" in PowerPoint')
    assert noisy is not None and noisy.verb == "click_ax" and noisy.args["text"] == "Create"


@pytest.fixture
def desktop(monkeypatch):
    cfg = AppConfig()
    cfg.agent.device_target = "macos"
    cfg.agent.speculative_next_step = True
    runtime = SimpleNamespace(cfg=cfg, _emit_debug_trace=AsyncMock(), llm=SimpleNamespace(last_ttft_ms=1),
                              intent_revision=1, wait_for_visual_update=AsyncMock(),
                              _resume_event=asyncio.Event(), _cancel_event=asyncio.Event())
    runtime._resume_event.set()
    window = Window(19, 45, (-1600, 0, 1400, 800), 2, "Google Chrome")
    target = SimpleNamespace(basis=window, display=2, align=AsyncMock(return_value=window))
    session = SimpleNamespace(
        window_target=target, mode="drive", drive_consent=True, base_runtime=runtime, runtime=runtime,
        latest_app_frame=ScreenFrame(b"frame", 1280, 720), display_id=2, latest_app_seq=1, client_capabilities=set(),
        _resolved_target=lambda: "macos", emit=AsyncMock(), set_label=AsyncMock(), next_cmd_id=lambda: "id",
        request_cmd=AsyncMock(return_value={"ok": True}), consume_asr_elapsed_ms=lambda: None,
    )
    monkeypatch.setattr(skydive_session, "desktop_windows", lambda: ({2: (-1920, 0, 1920, 1080)}, [window]))
    return session, skydive_session._SkydiveWireExecutor(session)


@pytest.mark.parametrize("case", ["ok", "wrong_field", "partial", "unknown", "pause"])
def test_one_decision_edits_only_the_verified_field(desktop, monkeypatch, case):
    session, executor = desktop
    initial = TextFocus("title", "window", 8, (3, 0))
    selected = TextFocus("other" if case == "wrong_field" else "title", "window", 8, (0, 2 if case == "partial" else 8))
    probe = Mock(side_effect=[None if case == "unknown" else initial, initial, selected])
    monkeypatch.setattr(skydive_session, "focused_text_at", probe)
    if case == "pause":
        session.runtime._resume_event.clear()
    command = parse_action_line('replace_text 320 200 "first\\nsecond"')
    result = asyncio.run(executor.execute(command, session.latest_app_frame))
    lines = [call.args[1]["line"] for call in session.request_cmd.await_args_list]
    expected = ['click 320 200', 'press cmd+a', 'type "first\\nsecond"']
    assert result.ok == (case == "ok")
    assert lines == expected[:{"ok": 3, "unknown": 1, "pause": 0}.get(case, 2)]


@pytest.mark.parametrize("case", ["success", "ordinary_client", "no_effect", "changed", "wrong_app", "cancelled"])
def test_native_stage_checks_before_and_after_dispatch(desktop, monkeypatch, case):
    session, executor = desktop
    session.runtime.cfg.agent.guarded_action_stages = True
    session.runtime.cfg.agent.post_action_fresh_timeout_ms = 0
    session.runtime.intent_revision = 1
    if case == "ordinary_client":
        monkeypatch.setattr(skydive_session.sys, "platform", "darwin")
        session.window_target = None
    frame = session.latest_app_frame
    stage = ActionStage(frame, 1, executor.stage_window)
    item = StageItem.parse('STAGE {"op":"select","app":"Google Chrome","x":320,"y":200,"before":"Overview"}')
    original = StageControl("tab-1", "Overview")
    before = StageControl("tab-2", "Overview") if case == "changed" else original
    after = StageControl("tab-1", "Overview", case != "no_effect")
    monkeypatch.setattr(skydive_session, "stage_control_at", Mock(side_effect=[original, before, after]))
    if case == "wrong_app":
        session.window_target.basis = Window(20, 47, (0, 0, 400, 600), 2, "Editor")
    if case == "cancelled":
        session.runtime.intent_revision += 1
    result = asyncio.run(executor.execute_stage_item(stage, item, frame))
    assert result.ok == (case in ("success", "ordinary_client"))
    assert session.request_cmd.await_count == int(case in ("success", "ordinary_client", "no_effect"))
    if case == "no_effect":
        assert result.error == "stage_effect_unverified"


def test_field_edit_waits_for_live_result_without_a_second_dispatch(desktop, monkeypatch):
    session, executor = desktop
    session.runtime.cfg.agent.guarded_action_stages = True
    session.runtime.intent_revision = 1
    session.runtime.wait_for_visual_update = AsyncMock()
    frame = session.latest_app_frame
    stage = ActionStage(frame, 1, executor.stage_window)
    item = StageItem.parse('STAGE {"op":"fill","app":"Google Chrome","x":320,"y":200,"before":"old","text":"new"}')
    original = StageControl("field", "old")
    changed = StageControl("field", "new")
    monkeypatch.setattr(skydive_session, "stage_control_at", Mock(side_effect=[original] * 5 + [changed]))
    focus = TextFocus("field", "window", 3, (0, 0))
    monkeypatch.setattr(skydive_session, "focused_text_at", Mock(side_effect=[focus, focus, TextFocus("field", "window", 3, (0, 3))]))
    result = asyncio.run(executor.execute_stage_item(stage, item, frame))
    assert result.ok
    assert [call.args[1]["line"] for call in session.request_cmd.await_args_list] == ["click 320 200", "press cmd+a", 'type "new"']
    session.runtime.wait_for_visual_update.assert_awaited_once()


def test_modal_or_foreground_change_cancels_input_without_raising_window(monkeypatch):
    monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace())
    original = Window(12, 1, (10, 10, 600, 400), 2, "Editor")
    panel = Window(12, 2, (30, 30, 200, 180), 2, "Editor")
    other = Window(14, 3, (40, 40, 700, 600), 2, "Other")
    windows = [original]
    monkeypatch.setattr(display_target, "desktop_windows", lambda: ({2: (0, 0, 800, 700)}, windows))
    target = display_target.DisplayTarget(2)
    target.pid = original.pid

    async def check():
        assert await target.align() == original
        windows.insert(0, panel)
        assert await target.align(before_input=True) is None
        assert await target.align() == panel
        windows.insert(0, other)
        assert await target.align(before_input=True) is None

    asyncio.run(check())


def test_pinned_session_initializes_before_runtime_is_available(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_DESKTOP_TRIAL", "1")
    monkeypatch.setenv("SKYDIVE_CAPTURE_DISPLAY_ID", "2")
    monkeypatch.setattr(skydive_session.sys, "platform", "darwin")
    cfg = AppConfig()
    cfg.context.runs_dir = tmp_path
    cfg.agent.device_target = "macos"
    cfg.agent.speculative_next_step = True
    cfg.vad.backend = "energy"
    base = SimpleNamespace(cfg=cfg, llm=object(), asr=object())
    session = skydive_session.SkydiveAppSession(Mock(), base)
    assert "replace_text X Y" in session.runtime.memory.system_prompt
    assert session.window_target.display == 2
