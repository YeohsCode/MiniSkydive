"""No networks or actual input. Live guest checks are reported separately."""

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest
from PIL import Image

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.types import ScreenFrame

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stream_runtime"))
try:
    from helljumper.contracts import Frame
    from helljumper.harness.codex_stdio import CodexStdio
    from helljumper.streaming.live import live_samples
    from helljumper.streaming.scheduler import ChunkScheduler
    from skydive_live.terra import VisionClient
    from skydive_live.window import WindowTask, WindowVideo, post_text, window_command
    if sys.platform == "darwin":
        from skydive_agent import stream_session
finally:
    sys.path.pop(0)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS stream entry point")
def test_direct_stream_entry_rejects_host_execution_before_opening_window():
    args = stream_session.parse_args(["--client", "unused", "--window", "927", "--execute"])
    with patch.object(stream_session, "window_by_id") as inspect, pytest.raises(SystemExit, match="--desk"):
        asyncio.run(stream_session.main(args))
    inspect.assert_not_called()


def view(number=1, color="white", **kw):
    defaults = dict(callback_ns=time.monotonic_ns(), window=927)
    return Frame(number, number * 250, Image.new("RGB", (151, 97), color), **{**defaults, **kw})


def test_complete_chunks_need_the_media_clock_without_inventing_a_frame():
    async def run(require_boundary):
        schedule = ChunkScheduler(4, 500)
        first = time.monotonic_ns() - 1_000_000_000
        schedule.push(view(0, callback_ns=first))
        schedule.push(view(1, callback_ns=first + 250_000_000))
        started, feed, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def source():
            try:
                started.set()
                await feed.wait()
                yield view(2, callback_ns=first + 500_000_000, idle=True)
                await asyncio.Event().wait()
            finally:
                closed.set()

        it = live_samples(source(), lambda: schedule, require_boundary=require_boundary)
        read = asyncio.create_task(anext(it))
        await started.wait()
        if require_boundary:
            assert not read.done()
            feed.set()
        frame, selected, (sealed,) = await asyncio.wait_for(read, 1)
        assert sealed.complete is require_boundary
        assert [f.frame for f in sealed.frames] == [0, 1]
        assert (frame is not None) == selected == require_boundary
        await it.aclose()
        assert closed.is_set()

    asyncio.run(run(False))
    asyncio.run(run(True))


def test_capture_gap_and_cancellation_never_fabricate_a_complete_chunk():
    async def run():
        schedule = ChunkScheduler(4, 500)
        stopped = asyncio.Event()

        async def source():
            try:
                yield view(1)
                yield view(4, discontinuity="capture_dropped_1")
                await asyncio.Event().wait()
            finally:
                stopped.set()

        it = live_samples(source(), lambda: schedule, require_boundary=True)
        assert (await anext(it))[2] == []
        _, _, (chunk,) = await anext(it)
        assert not chunk.complete
        read = asyncio.create_task(anext(it))
        await asyncio.sleep(0)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        assert stopped.is_set()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="Window entry requires ScreenCaptureKit")
def test_window_cli_requires_explicit_visual_and_input_opt_ins():
    args = ["--client", "unused", "--window", "927"]
    legacy = stream_session.parse_args(args)
    assert not legacy.visual_terra and not legacy.execute and legacy.observer == stream_session.OBSERVER
    opt_in = args + ["--visual-terra"]
    visual = stream_session.parse_args(opt_in)
    assert visual.visual_terra and visual.observer == "none" and not visual.execute
    local = stream_session.parse_args(opt_in + ["--observer", stream_session.OBSERVER])
    assert local.visual_terra and local.observer == stream_session.OBSERVER and not local.execute
    for invalid in (args + ["--vis"], args + ["--observer", "none"],
                    opt_in + ["--plan-only"], opt_in + ["--one-click"],
                    opt_in + ["--region", "1", "1", "30", "30", "--execute"]):
        with pytest.raises(SystemExit):
            stream_session.parse_args(invalid)


@pytest.mark.skipif(sys.platform != "darwin", reason="Window entry requires ScreenCaptureKit")
def test_window_dispatch_rechecks_current_intent_after_focus_probe():
    async def run():
        args = stream_session.parse_args(["--client", "unused", "--window", "927", "--visual-terra", "--execute"])
        ui = NS(returncode=None, stdout=NS(at_eof=lambda: False))
        with patch.object(stream_session, "window_by_id", return_value=NS(pid=42)):
            session = stream_session.StreamSession(args, ui)
        session.task = asyncio.current_task()
        session.last_callback = time.monotonic_ns()
        session.control = WindowVideo(927, Mock(), observe=False)
        snapshot = view()
        session.control.push(snapshot)
        session.control.basis = snapshot

        def lose_focus(pid):
            session.task_id += 1
            return True

        with patch.object(stream_session, "visibility", return_value=(0, True)), \
                patch("skydive_live.window.ordinary_window", side_effect=lose_focus), \
                patch.object(stream_session, "dispatch", new=AsyncMock()) as post:
            assert await session.post_window(snapshot, "CLICK 1 2") == "stale_visual_basis"
            post.assert_not_awaited()
    asyncio.run(run())


def test_ram_history_recalls_without_accessing_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = Mock(side_effect=AssertionError("filesystem access"))
    for operation in ("open", "mkdir", "read_text", "write_bytes", "is_file", "is_dir"):
        monkeypatch.setattr(Path, operation, calls)
    history = HistoryStore(memory_only=True)
    history.log_user_input("temporary request", source="typed")
    for i in range(1, 67):
        history.save_frame(ScreenFrame(bytes([i]), 2, 2, seq=i))
    result = history.recall_window(range_kind="seq", range_start=1, range_end=66, max_images=3)
    assert result.frames and result.frames[-1].seq == 66
    assert min(f.seq for f in result.frames) >= 3
    assert "temporary request" in history.session_index()
    with pytest.raises(ValueError):
        HistoryStore(memory_only=True, include_legacy_sessions=True)
    calls.assert_not_called()


@pytest.mark.parametrize("line,wire", [
    ("click 150 96", "CLICK 1000 1000"), ("double_click 0 48", "DOUBLE_CLICK 0 500"),
    ("click 151 96", None), ("click 17 97", None), ('type "Hi ☀️"', "TYPE Hi ☀️"),
    ('type "123456789012345😀"', "TYPE 123456789012345😀"), ("hotkey cmd+f", "HOTKEY cmd+f"),
    ("hotkey cmd+q", None), ('open_app "Something"', None),
])
def test_only_supported_commands_and_in_bounds_points(line, wire):
    assert window_command(parse_action_line(line), (151, 97)) == wire


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires NSString character boundaries")
def test_window_typing_stops_on_focus_loss_cancel_or_nonmatching_pid():
    async def run():
        window = NS(pid=21)
        value = "123456789012345😀e\u0301"
        for change, cancel, expected in ((True, False, "input_focus_changed"),
                                         (False, True, "stale_or_cancelled"), (False, False, "input_posted")):
            send = AsyncMock(return_value="input_posted")
            focused = Mock(side_effect=[(21, "one"), (21, "two" if change else "one")])
            active = Mock(side_effect=[True, not cancel])
            assert await post_text(window, value, active, send, focused) == expected
            assert send.await_count == (1 if change or cancel else 2)
            delivered = "".join(c.args[1][5:] for c in send.await_args_list)
            assert delivered == (value[:15] if change or cancel else value)
        send = AsyncMock()
        assert await post_text(window, "a", lambda: True, send, lambda: (22, "other")) == "stale_or_cancelled"
        send.assert_not_awaited()
    asyncio.run(run())


def test_wrong_windows_stalls_and_lost_buffers_cannot_authorize_input():
    video = WindowVideo(927, Mock(), observe=True)
    with pytest.raises(RuntimeError):
        video.push(view(window=24))
    video.push(view(callback_ns=time.monotonic_ns() - 1_600_000_000))
    with pytest.raises(RuntimeError):
        video.frame()
    video.push(view(2))
    frame = video.frame(1)
    video.begin(1, [{"type": "image", "url": frame.data_url()}], True)
    assert video.permits(video.basis)
    video.push(view(3, discontinuity="lost"))
    assert not video.permits(video.basis)
    with pytest.raises(RuntimeError):
        video.push(view(3))


def test_only_receipted_visual_change_can_veto():
    log = Mock()
    video = WindowVideo(927, log, observe=True)
    video.push(view())
    first = video.frame(1)
    video.begin(1, [{"type": "image", "url": first.data_url()}], True)
    video.push(view(2, "black"))
    changed = NS(frame=2, window=927, generation=1,
                 metrics=dict(complete=True, callback_ns=video.latest.callback_ns, page_refresh=True, commit=8))
    video.observe(changed)
    assert video.gate.veto(parse_action_line("click 28 11"), video.current(), time.monotonic_ns())
    video.push(view(3))
    assert not video.gate.veto(parse_action_line("click 28 11"), video.current(), time.monotonic_ns())
    video.new_goal()
    assert video.gate.cut is None and video.basis is None and not video.sources


def test_turn_isolation_preserves_inputs_and_user_configuration(tmp_path):
    async def run():
        client = VisionClient("unused", "test")
        client.temp = NS(name=str(tmp_path))
        params = dict(model="test", ephemeral=True, cwd=str(tmp_path), config={"other": True})
        inventory = dict(cwd=str(tmp_path), skills=[dict(path="/one"), dict(path="/two", enabled=False)], errors=[])
        for bad in [dict(data=[]), dict(data=[dict(inventory, errors=["unavailable"])]),
                    dict(data=[dict(inventory, cwd="/unexpected")]), dict(data=[dict(inventory, skills=[{}])])]:
            with patch.object(CodexStdio, "request", new=AsyncMock(return_value=bad)) as rpc:
                with pytest.raises(RuntimeError):
                    await client.request("thread/start", params)
                assert rpc.await_count == 1
        with patch.object(CodexStdio, "request", new=AsyncMock(side_effect=[dict(data=[inventory]), 27, 99])) as rpc:
            assert await client.request("thread/start", params) == 27
            assert await client.request("turn/start", {"input": []}) == 99
            first, second, third = [c.args for c in rpc.await_args_list]
            assert first == ("skills/list", dict(cwds=[str(tmp_path)], forceReload=True))
            assert second[1]["config"] == {"other": True, "skills": {"config": [
                dict(path="/one", enabled=False), dict(path="/two", enabled=False),
            ]}}
            assert third == ("turn/start", {"input": []})
            assert params["config"] == {"other": True}
    asyncio.run(run())


def test_read_only_never_posts_even_when_controller_is_called_directly():
    post = AsyncMock()
    video = WindowVideo(927, Mock(), observe=False)
    trial = WindowTask(video, 3, execute=False, post=post)
    cmd = parse_action_line("click 0 0")
    with pytest.raises(RuntimeError, match="Read-only"):
        asyncio.run(trial.perform(cmd, None))
    assert trial.proposal is cmd
    post.assert_not_awaited()


def test_missing_basis_unverified_post_and_final_call_stop():
    async def run():
        post = AsyncMock(return_value="refused")
        video = WindowVideo(927, Mock(), observe=False)
        trial = WindowTask(video, 3, execute=True, post=post)
        cmd = parse_action_line("click 20 20")
        video.push(view())
        frame = video.frame()
        assert not (await trial.perform(cmd, frame)).ok
        post.assert_not_awaited()
        trial.main.calls = 1
        video.begin(1, [dict(type="image", url=frame.data_url())], True)
        with pytest.raises(RuntimeError, match="refused"):
            await trial.perform(cmd, frame)
        assert not (await trial.perform(cmd, frame)).ok
        trial.main.calls = 3
        with pytest.raises(RuntimeError, match="verify"):
            await trial.perform(cmd, frame)
        post.assert_awaited_once()
        assert trial.posted_ns == 0
    asyncio.run(run())
