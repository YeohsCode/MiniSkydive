import base64
import io
import json
import math
import struct

import numpy as np
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import normalized_to_logical, resolve_app_name
from skydive_agent.actions.display_target import window_display
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, resample_pcm16, translate_command_to_skydive
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ScreenFrame


def _make_jpeg(w: int = 800, h: int = 500) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 40, 50)).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def _speech_pcm24k(seconds: float = 0.25, freq: float = 440.0, amp: int = 12000) -> bytes:
    n = int(24000 * seconds)
    t = np.arange(n, dtype=np.float32) / 24000.0
    sig = (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.int16)
    return sig.tobytes()


def _silence_pcm24k(seconds: float = 0.6) -> bytes:
    return np.zeros(int(24000 * seconds), dtype=np.int16).tobytes()


class StubDualModeLLM:
    def __init__(self):
        self.last_usage = {}
        self.last_ttft_ms = 5.0
        self.calls = []

    async def stream_fast_action(self, messages):
        self.calls.append(("fast", messages))
        self.last_usage = {"prompt_tokens": 420}
        yield "click 400 250 left\n"
        yield 'type "hi"\n'
        yield 'done "typed"\n'

    async def reflect_low_thinking(self, messages) -> LLMCallResult:
        self.calls.append(("reflect", messages))
        return LLMCallResult(
            content=json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "Clicked center and typed hi",
                "confidence": 0.95,
            }),
            reasoning_content="looks good",
            elapsed_ms=8.0,
            usage={"prompt_tokens": 550},
        )

    async def aclose(self):
        return None


def test_window_screen_uses_largest_intersection_instead_of_pointer():
    screens = {1: (0, 0, 2056, 1329), 2: (-1920, -429, 1920, 1080), 3: (-1920, 651, 1920, 1080)}
    assert window_display((-1600, -310, 1550, 920), screens) == 2
    assert window_display((-1600, 610, 1550, 920), screens) == 3
    assert window_display((-120, 10, 1600, 900), screens) == 1
    assert window_display((5000, 5000, 500, 500), screens) is None


def test_macos_helpers_and_skydive_command_translation():
    # Retina-safe logical point mapping
    lx, ly = normalized_to_logical(500, 250, bounds=(0.0, 0.0, 1470.0, 956.0))
    assert lx == 735.0 and ly == 239.0
    assert resolve_app_name("微信") == "WeChat"
    assert resolve_app_name("浏览器") == "Google Chrome"
    assert resolve_app_name("PPT") == resolve_app_name("PowerPoint") == "Microsoft PowerPoint"
    assert resolve_app_name("WPS") == "wpsoffice"

    # Pixel coordinate mapping (exact 1:1 native resolution)
    from skydive_agent.actions.executor import coords_to_logical
    f1470 = ScreenFrame(jpeg_bytes=b"x", width=1470, height=956, seq=1)
    px, py = coords_to_logical(1310, 292, frame=f1470, bounds=(0.0, 0.0, 1470.0, 956.0), coord_space="pixel")
    assert px == 1310.0 and py == 292.0

    frame = ScreenFrame(jpeg_bytes=b"x", width=800, height=500, seq=3)
    line, tgt = translate_command_to_skydive(ActionCommand("click", {"x": 500, "y": 500, "button": "left"}, "click 500 500"), frame, display_id=1)
    assert line == "click 400 250"
    assert tgt == {"x": 400, "y": 250, "display": 1}

    line2, _ = translate_command_to_skydive(ActionCommand("double_click", {"x": 1000, "y": 0}, "double_click 1000 0"), frame)
    assert line2 == "double 799 0"

    line3, _ = translate_command_to_skydive(ActionCommand("right_click", {"x": 250, "y": 500}, "right_click 250 500"), frame)
    assert line3 == "click 200 250 right"

    line4, _ = translate_command_to_skydive(ActionCommand("hotkey", {"keys": ["cmd", "l"]}, "hotkey cmd+l"), frame)
    assert line4 == "press cmd+l"

    # 24kHz -> 16kHz downsampling length check
    pcm24 = _speech_pcm24k(0.1)
    pcm16 = resample_pcm16(pcm24, 24000, 16000)
    assert abs(len(pcm16) - 1600 * 2) <= 4


def test_background_request_never_falls_back_to_physical_drive(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    runtime = SkyDiveRuntime(cfg, llm=StubDualModeLLM(), asr=MockASR())
    app = create_app(runtime=runtime)
    with TestClient(app) as client, client.websocket_connect("/v1/session") as socket:
        socket.send_json({"type": "session.create", "data": {"mode": "background", "modes": ["drive"]}})
        assert socket.receive_json()["data"]["code"] == "unsupported_mode"
        session = next(iter(app.state.sessions._app_sessions.values()))
        assert session.mode == "dry-run" and not session.drive_consent


def test_recording_commit_transcribes_once_and_rejects_invalid_audio(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.dry_run = True
    asr = MockASR("打开浏览器")
    runtime = SkyDiveRuntime(cfg, llm=StubDualModeLLM(), asr=asr)
    with TestClient(create_app(runtime=runtime)) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "data": {"live": False, "mode": "dry-run"}})
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["data"]["label"] == "Paused"

            def commit(samples):
                encoded = base64.b64encode(samples).decode("ascii")
                ws.send_json({"type": "input.audio.commit", "data": {"samples": encoded, "sample_rate": 16000}})

            commit(b"\x00\x00" * 100)
            for invalid in (b"\x01", b"\x01\x02" * 320001):
                commit(invalid)
                assert ws.receive_json()["type"] == "error"
            assert asr.calls == 0
            commit(b"\x01\x02" * 8000)
            assert ws.receive_json()["data"]["detail"] == "Transcribing"
            transcript = ws.receive_json()
            assert transcript["type"] == "live.transcript"
            assert transcript["data"]["final"] is True
            assert asr.calls == 1


def test_api_stop_targets_connected_app_without_creating_shadow_session(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    runtime = SkyDiveRuntime(
        cfg, llm=StubDualModeLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="stop-base"),
    )
    with TestClient(create_app(runtime=runtime)) as client:
        with client.websocket_connect("/v1/session") as socket:
            socket.send_json({"type": "session.create", "data": {"mode": "drive", "drive_consent": True}})
            session_id = socket.receive_json()["data"]["session"]
            socket.send_bytes(MEDIA_HEADER.pack(1, 0.1, 7) + _make_jpeg())
            socket.send_json({"type": "input.text.append", "data": {"text": "click"}})
            while socket.receive_json()["type"] != "computer.commands":
                pass
            response = client.post("/v1/control/stop", json={"session_id": session_id})
            assert response.json()["ok"]
            sessions = client.get("/v1/sessions").json()["sessions"]
            assert [(entry["kind"], entry["state"]) for entry in sessions if entry["session_id"] == session_id] == [("app", "idle")]


def test_skydive_session_text_and_live_vad_asr_roundtrip(tmp_path):
    llm = StubDualModeLLM()
    asr = MockASR("Click center and type test")
    cfg = AppConfig(vad=VADConfig(backend="energy", start_ms=60, hangover_ms=150, speech_dbfs=-30.0))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=llm, asr=asr, history=HistoryStore(tmp_path, session_id="ff-base"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            # 1. Handshake
            ws.send_json({
                "type": "session.create",
                "id": "e1",
                "ts": 0.0,
                "data": {
                    "client": "Skydive-Agent.app/0.2",
                    "displays": [{"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0, "origin": [0, 0]}],
                    "modes": ["dry-run", "background", "drive"],
                    "mode": "drive",
                    "drive_consent": True,
                    "input_backend": "quartz",
                },
            })
            created = ws.receive_json()
            assert created["type"] == "session.created"
            assert created["data"]["brain"] == "skydive-agent/0.1"
            label = ws.receive_json()
            assert label["type"] == "computer.label.updated"

            # 2. Push binary ScreenCaptureKit JPEG frame (800x500)
            jpg = _make_jpeg(800, 500)
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 7) + jpg)

            # 3. Send text task and acknowledge streamed computer.commands
            ws.send_json({"type": "debug.trace.toggle", "data": {"enabled": True}})
            ws.send_json({"type": "input.text.append", "id": "e2", "ts": 0.2, "data": {"text": "Click center and type hi"}})

            seen_cmds = []
            seen_types = []
            trace_kinds = set()
            for _ in range(30):
                ev = ws.receive_json()
                seen_types.append(ev["type"])
                if ev["type"] == "debug.trace":
                    trace_kinds.add(ev["data"]["kind"])
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        seen_cmds.append(c["line"])
                        assert c["mode"] == "drive"
                        assert c["frame_seq"] == 7
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert seen_cmds == ["click 400 250", 'type "hi"', 'done "typed"']
            assert seen_types.count("input.highlight") == 1
            assert "clock.report" in seen_types
            assert {"task", "exec", "llm"} <= trace_kinds

            # Verify 100% KV-cache prefix equality between fast call and reflect call!
            assert len(llm.calls) == 2
            fast_msgs = llm.calls[0][1]
            reflect_msgs = llm.calls[1][1]
            assert reflect_msgs[: len(fast_msgs)] == fast_msgs

            # 4. Live mode: 24kHz PCM16 -> local VAD -> remote ASR -> live.transcript + auto task
            ws.send_json({"type": "debug.trace.toggle", "data": {"enabled": False}})
            ws.send_json({"type": "live.start", "id": "e3", "ts": 1.0, "data": {"provider": "skydive:silero-vad+qwen3-asr"}})
            live_on = None
            for _ in range(5):
                ev = ws.receive_json()
                if ev["type"] == "live.state":
                    live_on = ev
                    break
            assert live_on is not None and live_on["data"]["on"] is True
            # Drain label update if emitted
            ws.send_bytes(MEDIA_HEADER.pack(2, 1.1, 1) + _speech_pcm24k(0.25))
            ws.send_bytes(MEDIA_HEADER.pack(2, 1.4, 2) + _silence_pcm24k(0.35))

            got_transcript = False
            for _ in range(30):
                ev = ws.receive_json()
                assert ev["type"] != "debug.trace"
                if ev["type"] == "live.transcript" and ev["data"]["text"] == "Click center and type test":
                    got_transcript = True
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack2_" + c["cmd_id"],
                            "ts": 1.6,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 1.6}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done" and ev["data"]["task_id"] == "2":
                    break

            assert got_transcript is True
            assert asr.calls == 1


def test_assistant_popup_say_reply_without_gui_clicks(tmp_path):
    class SayOnlyLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 3.0

        async def stream_fast_action(self, messages):
            self.last_usage = {"prompt_tokens": 300}
            yield 'say "The screen shows a blue Search Box and Search Button."\n'
            yield 'done "answered"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "Answered user question directly.",
                    "reply": "",
                    "confidence": 0.99,
                }),
                elapsed_ms=5.0,
                usage={"prompt_tokens": 410},
            )

        async def aclose(self):
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=SayOnlyLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="say-test"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "id": "s1",
                "ts": 0.0,
                "data": {"client": "Skydive-Agent.app/0.2", "displays": [], "modes": ["drive"], "mode": "drive", "drive_consent": True},
            })
            ws.receive_json()
            ws.receive_json()
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _make_jpeg(800, 500))
            ws.send_json({"type": "input.text.append", "id": "s2", "ts": 0.2, "data": {"text": "What is on my screen?"}})

            said_texts = []
            gui_cmds = []
            for _ in range(25):
                ev = ws.receive_json()
                if ev["type"] == "say":
                    said_texts.append(ev["data"]["text"])
                if ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        gui_cmds.append(c["line"])
                        ws.send_json({
                            "type": "computer.command.results",
                            "id": "ack_" + c["cmd_id"],
                            "ts": 0.3,
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 0.3}]},
                        })
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert said_texts == ["The screen shows a blue Search Box and Search Button."]
            assert gui_cmds == ['done "answered"']


def test_parser_robustness_and_fresh_frame_per_task(tmp_path):
    from skydive_agent.actions.parser import parse_action_line

    # Bug regression: contractions, smart quotes, and backticks must NEVER be dropped
    c1 = parse_action_line("say It's all done!")
    assert c1 is not None and c1.verb == "say" and c1.args["text"] == "It's all done!"
    c2 = parse_action_line("say “浏览器已经打开了”")
    assert c2 is not None and c2.verb == "say" and c2.args["text"] == "浏览器已经打开了"
    c3 = parse_action_line('`open_url "https://github.com"`')
    assert c3 is not None and c3.verb == "open_url" and c3.args["text"] == "https://github.com"
    c4 = parse_action_line("click (166, 547)")
    assert c4 is not None and c4.verb == "click" and c4.args == {"x": 166, "y": 547}
    c5 = parse_action_line("click 0.52 0.38")
    assert c5 is not None and c5.verb == "click" and c5.args == {"x": 520, "y": 380}

    # Bug regression: Task #2 must fetch a FRESH screenshot from frame_provider (never stale Task #1 frame)
    seen_seqs = []

    def provider(seq: int) -> ScreenFrame:
        seen_seqs.append(seq)
        return ScreenFrame(jpeg_bytes=_make_jpeg(), width=800, height=500, seq=seq)

    class TwoTaskLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            yield 'say "ok"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=2.0,
            )

        async def aclose(self):
            return None

    import asyncio

    async def _run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.agent.auto_capture_screen = False
        rt = SkyDiveRuntime(
            cfg,
            llm=TwoTaskLLM(),
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="fresh-frame"),
            frame_provider=provider,
        )
        await rt.submit_text("task 1", wait=True)
        count_after_1 = len(seen_seqs)
        assert count_after_1 == 1  # say-only skips redundant duplicate post-action screenshot
        await rt.submit_text("task 2", wait=True)
        assert len(seen_seqs) == count_after_1 + 1  # Task 2 still fetched its own fresh initial frame!
        await rt.aclose()

    asyncio.run(_run())


def test_translate_command_to_skydive_scales_downscaled_pixel_frame() -> None:
    """Pixel coordinates emitted on a downscaled model frame must scale cleanly to the App's capture frame."""
    from skydive_agent.actions.parser import parse_action_line

    app_frame = ScreenFrame(jpeg_bytes=b"x", width=1280, height=800, seq=10)
    model_frame = ScreenFrame(jpeg_bytes=b"y", width=640, height=400, seq=10)
    cmd = parse_action_line("click 320 200")
    assert cmd is not None
    wire, target = translate_command_to_skydive(
        cmd,
        app_frame,
        display_id=1,
        coord_space="pixel",
        model_frame=model_frame,
    )
    assert wire == "click 640 400"
    assert target == {"x": 640, "y": 400, "display": 1}


def test_build_ink_stroke_generates_smooth_overlay_paths() -> None:
    """Drawing primitives must produce smooth desktop overlay ink polylines for live 60 FPS stroke rendering."""
    from skydive_agent.actions.parser import parse_action_line
    from skydive_agent.api.skydive_session import _build_ink_stroke

    frame = ScreenFrame(jpeg_bytes=b"x", width=1470, height=956, seq=1)
    c_cmd = parse_action_line("circle 735 400 45")
    e_cmd = parse_action_line("ellipse 735 280 35 75 30")
    s_cmd = parse_action_line("stroke 735 450 730 620 720 780")
    assert c_cmd and e_cmd and s_cmd

    c_pts, c_col, fw, fh = _build_ink_stroke(c_cmd, frame, "pixel")
    e_pts, e_col, _, _ = _build_ink_stroke(e_cmd, frame, "pixel")
    s_pts, s_col, _, _ = _build_ink_stroke(s_cmd, frame, "pixel")

    assert (fw, fh) == (1470, 956)
    assert len(c_pts) >= 30 and c_col == "gold"
    assert len(e_pts) >= 30 and e_col == "rose"
    assert len(s_pts) >= 10 and s_col == "emerald"




