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
from skydive_agent.actions.image_transfer import ImageTransfer
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.api import skydive_session
from skydive_agent.agent.stages import ActionStage, StageItem
from skydive_agent.config import AppConfig
from skydive_agent.types import ScreenFrame


def test_download_requires_a_new_decodable_named_file(tmp_path):
    previous = tmp_path / "old.jpg"
    Image.new("RGB", (8, 8)).save(previous)
    transfer = ImageTransfer(7, started_ns=time.time_ns() + 1_000_000_000)
    transfer.note_name("old.jpg")
    assert transfer.confirmed_file((tmp_path,)) is None
    transfer = ImageTransfer(7, started_ns=0)
    transfer.note_name("../old.jpg")
    assert transfer.filename is None
    transfer.note_name("current.png")
    target = tmp_path / "current.png"
    target.symlink_to(previous)
    assert transfer.confirmed_file((tmp_path,)) is None
    target.unlink()
    target.write_bytes(b"not an image")
    assert transfer.confirmed_file((tmp_path,)) is None
    Image.new("RGB", (8, 8)).save(target)
    assert transfer.confirmed_file((tmp_path,)) == target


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


@pytest.mark.parametrize("filename", [None, "pending.png"])
def test_unconfirmed_image_allows_editor_and_new_document_but_not_link_paste(desktop, monkeypatch, filename):
    session, executor = desktop
    monkeypatch.setattr(executor, "_clipboard", lambda: (21, True))
    opener = AsyncMock()
    opener.execute.return_value = SimpleNamespace(ok=True)
    session.select_window = AsyncMock(return_value=True)
    monkeypatch.setattr(executor, "_local_executor", lambda: opener)
    frame = session.latest_app_frame

    async def transfer():
        await executor.execute(parse_action_line("click 320 200 right"), frame)
        executor.transfer.filename = filename
        probe = Mock(side_effect=AssertionError("opening an editor must not inspect downloads"))
        monkeypatch.setattr(executor.transfer, "confirmed_file", probe)
        result = await executor.execute(parse_action_line('open_app "PowerPoint"'), frame)
        assert result.ok
        opener.execute.assert_awaited_once()
        session.select_window.assert_awaited_once_with("Microsoft PowerPoint")
        editor = Window(22, 50, (-1600, 0, 1400, 800), 2, "Microsoft PowerPoint")
        session.window_target.basis = session.window_target.align.return_value = editor
        assert (await executor.execute(parse_action_line("hotkey CMD+N"), frame)).ok
        assert (await executor.execute(parse_action_line('type "Title"'), frame)).ok
        session.runtime.wait_for_visual_update.assert_not_awaited()
        probe.assert_not_called()
        paste = parse_action_line("hotkey CMD+V")
        assert (await executor.execute(paste, frame)).error == "clipboard_missing_bitmap"
        monkeypatch.setattr(executor, "_clipboard", lambda: (22, False))
        assert (await executor.execute(paste, frame)).error == "clipboard_missing_bitmap"
        monkeypatch.setattr(executor, "_clipboard", lambda: (23, True))
        assert (await executor.execute(paste, frame)).ok
        assert session.request_cmd.await_count == 4

    asyncio.run(transfer())


@pytest.mark.parametrize("case", ["ready", "pause", "superseded", "window_changed", "consent_revoked", "wrong_folder"])
def test_named_image_wait_is_interruptible(desktop, monkeypatch, case):
    session, executor = desktop
    editor = Window(22, 50, (-1600, 0, 1400, 800), 2, "Microsoft PowerPoint")
    session.window_target.basis = session.window_target.align.return_value = editor
    transfer = executor.transfer = ImageTransfer(21, filename="current.png")
    probe = Mock(side_effect=[None, Path.home() / "Downloads" / "current.png"])
    monkeypatch.setattr(transfer, "confirmed_file", probe)

    async def wake(timeout):
        assert 0 < timeout <= 0.1
        if case == "pause":
            session.runtime._resume_event.clear()
        elif case == "superseded":
            session.runtime.intent_revision += 1
        elif case == "window_changed":
            session.window_target.align.return_value = None
        elif case == "consent_revoked":
            session.drive_consent = False

    session.runtime.wait_for_visual_update.side_effect = wake
    folder = "Desktop" if case == "wrong_folder" else "Downloads"
    result = asyncio.run(executor.execute(parse_action_line(f'type "~/{folder}/current.png"'), session.latest_app_frame))
    assert result.ok == (case == "ready")
    assert session.request_cmd.await_count == int(case == "ready")
    session.runtime.wait_for_visual_update.assert_awaited_once()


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
