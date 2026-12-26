import asyncio
import io
import json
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


def test_missing_app_and_device_frame_never_supply_preview_for_real_input():
    session = Mock()
    cfg = AppConfig()
    cfg.agent.dry_run = False
    session.runtime.cfg = cfg
    session.latest_app_frame = None
    session._resolved_target.return_value = "android"
    session._capture_local_target.side_effect = RuntimeError("no device")
    assert skydive_session.SkydiveAppSession._provide_latest_frame(session, 10) is None
    cfg.agent.dry_run = True
    assert skydive_session.SkydiveAppSession._provide_latest_frame(session, 11).seq == 11


def test_ax_click_cannot_be_acknowledged_by_an_unsupported_wire(desktop):
    session, executor = desktop
    result = asyncio.run(executor.execute(parse_action_line('click_ax "Create"'), session.latest_app_frame))
    assert not result.ok and result.error == "unsupported_wire_action:click_ax"
    session.request_cmd.assert_not_awaited()


@pytest.fixture
def ax_tree(monkeypatch):
    from collections import UserList

    from skydive_agent.actions import desktop_facts as facts

    nodes = {"window": {"AXRole": "AXWindow", "AXChildren": UserList()}}
    front = ["window"]
    press = Mock(return_value=0)
    monkeypatch.setattr(facts.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(AXUIElementPerformAction=press))
    monkeypatch.setattr(facts, "_ax_attr", lambda el, key: nodes[el].get(key))
    monkeypatch.setattr(facts, "_ax_roots_for_frontmost", lambda: list(front))

    def add(name, enabled=1):
        key = len(nodes)
        nodes[key] = {"AXTitle": name, "AXRole": "AXButton", "AXEnabled": enabled}
        nodes["window"]["AXChildren"].append(key)

    return facts, add, press


def test_ax_click_requires_unique_enabled_exact_label(ax_tree):
    facts, add, press = ax_tree
    add("Don't Save")
    add("Save As")
    add("Save", 0)
    assert not facts.click_ax_control("Save")[0]
    add("Save")
    assert facts.visible_ax_controls() == ["Don't Save", "Save As", "Save"]
    assert facts.click_ax_control("Save") == (True, "ax_press:Save")
    press.assert_called_once_with(4, "AXPress")
    add("SAVE")
    assert not facts.click_ax_control("Save")[0]
    assert facts.visible_ax_controls() == ["Don't Save", "Save As"]
    press.assert_called_once()


def test_ax_press_failure_is_never_retried_as_a_global_click(ax_tree):
    facts, add, press = ax_tree
    add("Create")
    press.return_value = -25204
    assert not facts.click_ax_control("Create")[0]
    press.assert_called_once()


def test_ax_refuses_incomplete_or_changed_window(ax_tree, monkeypatch):
    facts, add, press = ax_tree
    add("Create")
    with monkeypatch.context() as m:
        m.setattr(facts, "_ax_roots_for_frontmost", Mock(side_effect=[["window"], ["new window"]]))
        assert facts.click_ax_control("Create") == (False, "ax_target_changed")
    for index in range(355):
        add(str(index))
    assert facts.click_ax_control("Create") == (False, "ax_scan_incomplete")
    assert not facts.visible_ax_controls()
    press.assert_not_called()


def test_quartz_chords_release_modifiers_before_next_input(monkeypatch):
    from skydive_agent.actions.executor import MacOSExecutor

    events = []
    fake = SimpleNamespace(
        CGEventCreateKeyboardEvent=lambda _, key, down: SimpleNamespace(key=key, down=down, flags="inherited"),
        CGEventSetFlags=lambda event, flags: setattr(event, "flags", flags),
        CGEventPost=lambda _, event: events.append((event.key, event.down, event.flags)),
        CGEventSetIntegerValueField=Mock(), CGEventKeyboardSetUnicodeString=Mock(),
        kCGEventFlagMaskCommand=1, kCGEventFlagMaskControl=2, kCGEventFlagMaskAlternate=4,
        kCGEventFlagMaskShift=8, kCGEventSourceUserData=0, kCGHIDEventTap=0,
    )
    monkeypatch.setitem(sys.modules, "Quartz", fake)
    executor = MacOSExecutor()
    for chord in (["cmd"], ["a", "b"], ["cmd", "left", "enter"]):
        with pytest.raises(ValueError, match="exactly one"):
            executor._press_keys_sync(chord)
    with monkeypatch.context() as m:
        m.setattr(fake, "CGEventCreateKeyboardEvent", Mock(side_effect=[object(), None]))
        with pytest.raises(RuntimeError, match="key pair"):
            executor._press_keys_sync(["cmd", "left"])
    assert not events
    executor._press_keys_sync(["cmd", "shift", "left"])
    executor._type_text_sync("X")
    executor._press_keys_sync(["enter"])
    assert events == [(123, True, 9), (123, False, 0), (0, True, 0), (0, False, 0),
                      (36, True, 0), (36, False, 0)]


def test_malformed_chord_cannot_turn_into_a_different_shortcut():
    for text in ("press +", "hotkey cmd++left", "press cmd+", "press enter please", "press +x"):
        assert parse_action_line(text) is None
    assert parse_action_line("hotkey cmd + shift + left").args["keys"] == ["cmd", "shift", "left"]


def test_video_peek_never_captures_an_unconfirmed_display(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_DESKTOP_TRIAL", "1")
    monkeypatch.setenv("SKYDIVE_CAPTURE_DISPLAY_ID", "2")
    monkeypatch.setattr(skydive_session.sys, "platform", "darwin")
    cfg = AppConfig()
    cfg.context.runs_dir = tmp_path
    cfg.agent.device_target = "macos"
    cfg.vad.backend = "energy"
    base = SimpleNamespace(cfg=cfg, llm=object(), asr=object())
    session = skydive_session.SkydiveAppSession(Mock(), base)
    session._capture_local_target = Mock(side_effect=AssertionError("captured a different desktop"))
    session.live_on = True
    session.display_id = 2
    assert session._peek_video_frame() is None
    assert session._provide_latest_frame(1) is None
    session.latest_app_frame = ScreenFrame(b"frame", 1280, 720, seq=8)
    session._confirmed_display_seq = 7
    assert session._peek_video_frame() is None
    assert session._provide_latest_frame(2) is None
    session._confirmed_display_seq = 8
    assert session._peek_video_frame() is session.latest_app_frame
    assert session._provide_latest_frame(3).jpeg_bytes == b"frame"
    session.display_id = 1
    assert session._peek_video_frame() is None
    assert session._provide_latest_frame(4) is None
    session.display_id = 2
    session.live_on = False
    assert session._peek_video_frame() is None
    session._capture_local_target.assert_not_called()


def test_pending_late_and_wrong_display_frames_cannot_feed_the_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_DESKTOP_TRIAL", "1")
    monkeypatch.setenv("SKYDIVE_CAPTURE_DISPLAY_ID", "2")
    monkeypatch.setattr(skydive_session.sys, "platform", "darwin")
    cfg = AppConfig()
    cfg.context.runs_dir = tmp_path
    cfg.agent.device_target = "macos"
    cfg.vad.backend = "energy"
    session = skydive_session.SkydiveAppSession(Mock(), SimpleNamespace(cfg=cfg, llm=object(), asr=object()))
    session.live_on = True
    session._maybe_trigger_screen_watch = AsyncMock()
    jpeg = io.BytesIO()
    Image.new("RGB", (32, 32)).save(jpeg, "JPEG")

    async def image(number):
        packet = skydive_session.MEDIA_HEADER.pack(1, time.time(), number)
        await session.handle_binary(packet + jpeg.getvalue())
        assert not session._frame_ready.is_set()
        assert session.latest_app_frame is None and session._peek_video_frame() is None

    async def result(seq, **data):
        future = asyncio.get_running_loop().create_future()
        session._fresh_frame_futures["q"] = future
        data.update(seq=seq, request_id="q", ok=True)
        await session.handle_json(json.dumps(dict(type="media.frame.result", data=data)))
        return future.result()

    async def run():
        await image(1)
        assert await result(1) is None
        await image(2)
        assert await result(2, display=1) is None
        await image(3)
        await image(4)
        assert await result(3, display=2) is None
        assert session.latest_app_frame is None
        await session.handle_json(json.dumps(dict(type="media.frame.meta", data=dict(display=2))))
        session._maybe_trigger_screen_watch.assert_not_awaited()
        assert session.latest_app_frame is None
        await session.handle_json(json.dumps(dict(type="media.frame.meta", data=dict(seq=4, display=2))))
        session._maybe_trigger_screen_watch.assert_awaited_once()
        assert session._frame_ready.is_set() and session.latest_app_frame.seq == 4
        assert await result(4, display=2) is session._peek_video_frame()
        await image(5)
        assert await result(5, display=2) is session.latest_app_frame
        assert session._peek_video_frame().seq == 5

    asyncio.run(run())
