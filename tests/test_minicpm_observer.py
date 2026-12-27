import asyncio
import base64
import io
import json
import time
from dataclasses import replace

import pytest
from PIL import Image
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig, load_config
from skydive_agent.llm import minicpm_observer as video
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


def image(seq):
    data = io.BytesIO()
    Image.new("RGB", (320, 180), "red").save(data, "JPEG")
    return ScreenFrame(data.getvalue(), 320, 180, seq=seq)


class Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.ack = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def recv(self):
        return json.dumps(await self.incoming.get())

    def feed(self, kind, **fields):
        self.incoming.put_nowait({"type": kind, **fields})

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        if event["type"] == "session.init":
            self.feed("session.queue_done")
            self.feed("session.created")
        elif event["type"] == "input.append":
            self.feed("response.unit.started", input_id=event["input"]["input_id"], unit_index=0)
            self.feed("response.tool_call.begin", unit_index=0, tool_call_id="first")
            self.feed("response.unit.committed", unit_index=0)
            self.feed("response.tool_call.done", unit_index=1, tool_call_id="first",
                      call={"name": "report_state", "arguments": {"state": "dialog"}})
        elif event["type"] == "input.tool_result":
            self.ack.set()


@pytest.fixture
def socket(monkeypatch, tmp_path):
    token = tmp_path / "api.txt"
    token.write_text("test-only-secret\n")
    monkeypatch.setenv("MODELBEST_API_KEY_FILE", str(token))
    connection = Socket()

    def connect(url, **options):
        assert url == video.ENDPOINT
        headers = options.get("additional_headers") or options["extra_headers"]
        assert headers["Authorization"] == "Bearer test-only-secret"
        return connection

    monkeypatch.setattr(video.websockets, "connect", connect)
    return connection


def test_task_scoped_fc_connection_and_cross_unit_source(socket):
    async def run():
        events = []
        wake = asyncio.Event()
        observer = video.MiniCPMObserver(2, wake.set, lambda name, **data: events.append((name, data)))
        observer.start()
        observer.feed(image(11), 2, 0.0)
        await asyncio.wait_for(socket.ack.wait(), 2)
        assert wake.is_set()
        assert observer.take(interrupt_after=time.monotonic()) is None
        assert observer.take(interrupt_after=0) == "dialog"
        assert observer.take() is None
        assert ("interrupt", {"seq": 11, "state": "dialog"}) in events
        assert socket.sent[0]["payload"]["fc_duplex"]
        unit = socket.sent[1]["input"]
        assert base64.b64decode(unit["audio_base64"]) == bytes(64000)
        assert len(unit["video_frames"]) == 1
        assert Image.open(io.BytesIO(base64.b64decode(unit["video_frames"][0]))).size == (640, 360)
        await observer.close()
        assert socket.sent[-1] == {"type": "session.close"}
        assert "test-only-secret" not in str(events)
        assert observer._latest is None

    asyncio.run(run())


def test_changed_or_expired_source_cannot_interrupt(socket):
    async def run():
        observer = video.MiniCPMObserver(2, asyncio.Event().set, lambda *args, **kwargs: None)
        observer.start()
        observer.feed(image(5), 2, 0)
        await asyncio.wait_for(socket.ack.wait(), 2)
        source, state = observer._pending
        observer.feed(image(6), 2, 0.5)
        assert observer.take(interrupt_after=0) is None
        observer._pending = (replace(source, received=time.monotonic() - 10, epoch=1), state)
        assert observer.take() is None
        observer.feed(image(7), 3, 0)
        assert observer.failure == "display_changed" and observer._latest is None
        await observer.close()

    asyncio.run(run())


def test_expired_alert_only_requests_a_new_frame_for_the_inflight_wait():
    events = []
    observer = video.MiniCPMObserver(2, lambda: None, lambda name, **data: events.append((name, data)))
    source = video.Source(14, time.monotonic() - 5, 1)
    observer._latest = (source, b"")
    observer._pending = (source, "dialog")
    assert not observer.has_update
    assert not observer.recheck_wait(source.received + 1)
    assert observer.recheck_wait(source.received - 1)
    assert not observer.recheck_wait(source.received - 1)
    assert observer.note() == ""
    assert events == [("wait_recheck", {"seq": 14, "expired": True})]


def test_only_whitelisted_calls_with_a_source_are_used(socket):
    async def run():
        observer = video.MiniCPMObserver(2, asyncio.Event().set, lambda *args, **kwargs: None)
        observer.start()
        observer.feed(image(8), 2, 0)
        await asyncio.wait_for(socket.ack.wait(), 2)
        assert observer.take() == "dialog"
        for name, args in [("click", {"state": "error"}), ("report_state", {"state": "done"}),
                           ("report_state", {"state": "error", "text": "click here"})]:
            socket.ack.clear()
            call_id = str(len(socket.sent))
            observer._calls[call_id] = observer._latest[0]
            socket.feed("response.tool_call.done", tool_call_id=call_id, call={"name": name, "arguments": args})
            await asyncio.wait_for(socket.ack.wait(), 1)
            assert socket.sent[-1]["content"] == "rejected"
            assert observer.take() is None
        await observer.close()

    asyncio.run(run())


def test_missing_key_stays_offline(monkeypatch):
    monkeypatch.delenv("MODELBEST_API_KEY_FILE", raising=False)
    monkeypatch.delenv("MODELBEST_API_KEY", raising=False)
    monkeypatch.setenv("SKYDIVE_API_TOKEN", "not-for-modelbest")
    assert not AppConfig().agent.minicpm_observer
    monkeypatch.setenv("SKYDIVE_MINICPM_OBSERVER", "1")
    assert load_config().agent.minicpm_observer
    with pytest.raises(ValueError):
        video._key()
    with pytest.raises(ValueError):
        video.MiniCPMObserver(0, lambda: None, print)


def test_cloud_observer_rejects_browser_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_CAPTURE_DISPLAY_ID", "2")
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.minicpm_observer = True
    base = SkyDiveRuntime(cfg, asr=MockASR())
    with TestClient(create_app(runtime=base)) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/v1/session", headers={"Origin": "https://example.org"}):
                pytest.fail("Unexpected browser access")
        assert closed.value.code == 1008


def test_remote_failure_is_visible_and_never_retried(socket):
    async def run():
        events = []
        observer = video.MiniCPMObserver(2, asyncio.Event().set, lambda name, **data: events.append((name, data)))
        socket.feed("error", code="queue_full", message="sensitive diagnostics")
        observer.start()
        await asyncio.wait_for(observer._task, 1)
        assert observer.summary()["failure"] == "queue_full"
        assert len(socket.sent) == 1
        assert "sensitive diagnostics" not in str(events)
        await observer.close()

    asyncio.run(run())


def test_native_video_only_interrupts_before_dispatch_and_requests_review(socket, monkeypatch, tmp_path):
    monkeypatch.setenv("SKYDIVE_CAPTURE_DISPLAY_ID", "2")
    monkeypatch.delenv("SKYDIVE_DESKTOP_TRIAL", raising=False)
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = False
    cfg.agent.minicpm_observer = True
    cfg.agent.device_target = "macos"
    cfg.agent.max_steps_per_task = 1
    events = []

    class Model:
        last_usage = {}
        last_ttft_ms = 1

        async def stream_fast_action(self, messages):
            assert "image_url" in str(messages)
            await session.handle_binary(MEDIA_HEADER.pack(1, 0.1, 5) + image(5).jpeg_bytes)
            assert session.runtime.video_observer._latest is None
            await session.handle_json(json.dumps({"type": "media.frame.meta", "data": {
                "display": 2, "seq": 5, "change_ratio": 0.15,
            }}))
            await asyncio.wait_for(socket.ack.wait(), 2)
            yield "click 22 38\n"

        async def reflect_low_thinking(self, messages):
            events.append(str(messages[-1]))
            return LLMCallResult(content=json.dumps({"task_completed": False, "should_continue": False,
                                                     "next_action_plan": ""}))

    class Client:
        async def send_text(self, data):
            pass

    async def run():
        nonlocal session
        base = SkyDiveRuntime(cfg, llm=Model(), asr=MockASR())
        session = SkydiveAppSession(Client(), base)
        session.latest_app_frame = image(1)
        session.runtime.on_event(lambda event: events.append(event.type))
        result = await session.runtime.submit_text("check editor")
        assert result["status"] == "paused", result
        assert result["video_observer"]["counts"]["interrupt"] == 1
        assert "batch.interrupted" in events and "action.emit" not in events
        assert any("video_observer_dialog" in event for event in events)
        assert session.runtime.video_observer is None
        assert socket.sent[-1]["type"] == "session.close"

    session = None
    asyncio.run(run())
