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
from skydive_agent.actions import private_input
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


def test_private_pointer_and_clipboard_do_not_use_global_input(monkeypatch):
    source = Window(11, 31, (0, 0, 400, 220), 2, "Source")
    target = Window(12, 32, (50, 0, 400, 220), 2, "Target")
    values = {source: "private 你好", target: ""}
    writes = []

    def set_value(element, key, value):
        assert key == "AXValue"
        writes.append(element)
        values[element] = value
        return 0

    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(AXUIElementSetAttributeValue=set_value))
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace())
    monkeypatch.setattr(private_input, "_check_background", lambda window: None)
    monkeypatch.setattr(private_input, "_control", lambda window, point: (window, "AXTextField"))
    monkeypatch.setattr(private_input, "_ax_attr", lambda element, key: values[element])
    frame = ScreenFrame(b"", 1600, 440)
    first = private_input.PrivateWindowInput(source, target)
    second = private_input.PrivateWindowInput(source, target)

    async def send(executor, raw):
        return await executor.execute(parse_action_line(raw), frame)

    async def run():
        assert (await send(first, "click 200 100")).ok and first.pointer == (100, 50)
        assert (await send(first, "hotkey cmd+c")).ok
        assert (await send(second, "click 1000 100")).ok and second.pointer == (150, 50)
        assert (await send(second, "hotkey cmd+v")).error == "private_clipboard_empty"
        assert (await send(first, "click 1000 100")).ok
        assert (await send(first, "hotkey cmd+v")).ok
        assert values[target] == values[source] and writes == [target]
        assert (await send(first, "hotkey cmd+a")).ok
        values[target] = "changed by another actor"
        assert (await send(first, "hotkey cmd+v")).error == "private_selection_changed"
        for raw in ['open_app "Chrome"', "hotkey cmd+tab", "right_click 10 10", "click 1600 10"]:
            assert not (await send(first, raw)).ok
        first.clear()
        assert "empty" in first.facts() and writes == [target]

    asyncio.run(run())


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


@pytest.mark.parametrize("command,owner", [
    ('open_url "https://example.org"', 'Browser'),
    ('open_app "PowerPoint"', 'Microsoft PowerPoint'),
])
@pytest.mark.parametrize("window_ready", [True, False])
def test_launch_before_window_selection_from_empty_desktop(desktop, monkeypatch, command, owner, window_ready):
    session, executor = desktop
    session.window_target.basis = None
    workspace = SimpleNamespace(URLForApplicationToOpenURL_=lambda url: SimpleNamespace(lastPathComponent=lambda: "Browser.app"))
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
        NSURL=SimpleNamespace(URLWithString_=str),
    ))
    events = []

    async def launch(cmd, frame):
        events.append(cmd.verb)
        return skydive_session.ActionResult(cmd)

    async def select(name):
        events.append(name)
        return window_ready

    monkeypatch.setattr(executor._local_macos, "execute", launch)
    session.select_window = select
    action = parse_action_line(command)
    result = asyncio.run(executor.execute(action, session.latest_app_frame))
    assert events == [action.verb, owner]
    assert result.ok == window_ready
    if not window_ready:
        assert result.error == "window_not_ready"


def test_browser_isolation_launches_on_demand_and_binds_only_its_pid(desktop, monkeypatch, tmp_path):
    session, executor = desktop
    monkeypatch.setenv("SKYDIVE_TRIAL_ISOLATE_CHROME", "1")
    monkeypatch.setattr(skydive_session.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    launcher = AsyncMock(side_effect=[SimpleNamespace(pid=301, returncode=None), SimpleNamespace(pid=302)])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launcher)
    session.window_target.seen = {1}
    assert executor._trial_profile is None
    for raw in ['open_app "Chrome"', 'open_url "https://example.org"']:
        result = asyncio.run(executor.execute(parse_action_line(raw), session.latest_app_frame))
        assert result.ok and session.window_target.pid == 301
        assert not session.window_target.seen
    assert launcher.await_count == 2
    assert all(f"--user-data-dir={tmp_path}" in call.args for call in launcher.await_args_list)
    assert launcher.await_args_list[1].args[-1] == "https://example.org"
    assert session.window_target.align.await_args_list[0].kwargs == {"timeout": 12}
    assert session.window_target.align.await_args_list[1].kwargs == {"timeout": 2.5}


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
