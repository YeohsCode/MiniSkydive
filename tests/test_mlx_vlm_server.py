"""Tests for the local Apple Silicon MLX-VLM OpenAI-compatible server."""
from __future__ import annotations

import asyncio
import base64
import io

import httpx
from PIL import Image

from skydive_agent.config import LLMConfig
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.llm.mlx_vlm_server import MLXVLMServerConfig, create_mlx_vlm_app


class _FakeVLMBackend:
    def __init__(self) -> None:
        self.model_id = "mlx-community/Qwen3-VL-4B-Instruct-4bit"
        self.max_model_len = 32768
        self.calls: list[dict] = []

    def stream_chat(self, *, messages, images, image_keys, max_tokens, temperature, enable_thinking, session_id):
        self.calls.append({
            "messages": messages,
            "num_images": len(images),
            "image_keys": list(image_keys),
            "enable_thinking": enable_thinking,
            "session_id": session_id,
        })
        if enable_thinking:
            yield '{"task_completed": true, "should_continue": false, "next_action_plan": ""}', None
            yield "", {"prompt_tokens": 512, "completion_tokens": 18, "total_tokens": 530}
        else:
            yield "click 240 175\n", None
            yield 'type "hello"\n', None
            yield "", {"prompt_tokens": 480, "completion_tokens": 12, "total_tokens": 492}

    def ingest_video_frame(self, *, image, image_key, session_id, frame_seq=0, text_before_image=""):
        self.calls.append({"video_frame_seq": frame_seq, "image_key": image_key, "session_id": session_id,
                           "text_before_image": text_before_image})
        return {"ok": True, "added_tokens": 256, "cached_tokens": 736}


def _sample_data_url() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (40, 120, 240)).save(buf, format="JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def test_mlx_vlm_server_streaming_dedup_and_reflection():
    backend = _FakeVLMBackend()
    app = create_mlx_vlm_app(MLXVLMServerConfig(model=backend.model_id), backend=backend)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as http:
            llm = UnifiedDualModeLLM(
                LLMConfig(dialect="qwen4", base_url="http://127.0.0.1:8000/v1", model=backend.model_id),
                http_client=http,
                session_id="test_mlx_s1",
            )
            assert await llm.detect_max_model_len() == 32768
            assert await llm._ensure_dedup_probe() is True

            img_url = _sample_data_url()
            msgs = [
                {"role": "system", "content": "You are MiniSkydive."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Click Search Box"},
                        {"type": "image_url", "image_url": {"url": img_url}},
                    ],
                },
            ]
            chunks = [c async for c in llm.stream_fast_action(msgs)]
            assert "".join(chunks) == 'click 240 175\ntype "hello"\n'
            assert llm.last_usage["prompt_tokens"] == 480
            assert backend.calls[-1]["num_images"] == 1
            assert backend.calls[-1]["enable_thinking"] is False

            # 验证实时视频流帧预灌入端点 /v1/stream/frame
            sf_resp = await http.post(
                "/v1/stream/frame",
                json={"session_id": "test_mlx_s1", "frame_seq": 7, "image_url": img_url},
            )
            assert sf_resp.status_code == 200 and sf_resp.json()["ok"] is True

            # 第二次请求复用同一张图时，应命中 cache:// 去重并在服务端正确还原 PIL Image
            ref = await llm.reflect_low_thinking(msgs)
            assert '"task_completed": true' in ref.content
            assert backend.calls[-1]["num_images"] == 1
            assert backend.calls[-1]["enable_thinking"] is True

    asyncio.run(_run())


def test_session_scoped_images_and_stream_identity():
    backend = _FakeVLMBackend()
    app = create_mlx_vlm_app(MLXVLMServerConfig(image_store_limit=2), backend=backend)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            a, b = ({"x-skydive-session-id": name} for name in ("a", "b"))
            frame = {"image_url": _sample_data_url(), "session_id": "a", "cache_key": "test"}
            assert (await client.post("/v1/stream/frame", json=frame, headers=b)).status_code == 400
            assert (await client.post("/v1/stream/frame", json=frame, headers=a)).status_code == 200
            key = backend.calls[-1]["image_key"]

            async def chat(headers, url, alias=None):
                content = [{"type": "image_url", "image_url": {"url": url, "cache_key": alias}}]
                return await client.post("/v1/chat/completions", headers=headers,
                                         json={"messages": [{"role": "user", "content": content}]})

            assert (await chat(b, "cache://test")).status_code == 409
            assert (await chat(a, "cache://test")).status_code == 200
            assert backend.calls[-1]["image_keys"] == [key]
            assert (await chat(a, frame["image_url"])).status_code == 200
            assert backend.calls[-1]["image_keys"] == [key]
            assert (await chat(a, "data:image/jpeg;base64,broken")).status_code == 400
            assert (await client.delete("/_dedup_session/a", headers=b)).status_code == 400
            assert (await client.delete("/_dedup_session/a", headers=a)).status_code == 200
            assert (await chat(a, "cache://test")).status_code == 409

    asyncio.run(run())


def test_generated_assistant_must_match_before_reuse():
    from skydive_agent.llm.mlx_vlm_server import _IncrementalKVSession, _Prompt

    class Layer:
        offset = 111

        def is_trimmable(self):
            return True

        def trim(self, n):
            self.offset -= n
            return n

    sess = _IncrementalKVSession(kv_cache=[Layer(), Layer()], next_pos=71,
                                 prompt=_Prompt(["p"], 90, 50), reply="old")
    turns = [{"role": "user", "content": "begin"}, {"role": "assistant", "content": "old"},
             {"role": "user", "content": "next"}]
    keys = [[], [], []]
    fps = ["p", "a", "u"]
    assert sess.append_delta(turns, ["changed", "a", "u"], keys) is None
    assert sess.append_delta(turns[:1] + turns[2:], ["p", "u"], [[], []]) is None
    text, skip = sess.append_delta(turns, fps, keys)
    assert text.startswith("<|im_end|>\n<|im_start|>user") and not skip and "old" not in text
    assert sess.cached_tokens == 111
    turns[1]["content"] = "actually executed"
    text, skip = sess.append_delta(turns, fps, keys)
    assert text.startswith("actually executed<|im_end|>\n<|im_start|>user")
    assert sess.cached_tokens == 90 and sess.next_pos == 50 and sess.reply is None
    assert all(layer.offset == 90 for layer in sess.kv_cache)


def test_preloaded_image_is_consumed_once_without_replaying_assistant():
    from skydive_agent.llm.mlx_vlm_server import (
        _IncrementalKVSession,
        _PendingFrame,
        _Prompt,
        _render_chatml_delta,
    )

    frame = _PendingFrame("img1", "", 103, 73)
    sess = _IncrementalKVSession(prompt=_Prompt(["first"], 100, 70), reply="open app", pending=frame)
    turns = [{"role": "user", "content": [{"type": "image"}]}, {"role": "assistant", "content": "open app"},
             {"role": "user", "content": [{"type": "image"}, {"type": "text", "text": "check"}]},
             {"role": "assistant", "content": "scroll"},
             {"role": "user", "content": [{"type": "image"}]}]
    text, skip = sess.append_delta(turns, ["first", "a", "u", "b", "u2"], [["old"], [], ["img1"], [], ["img1"]])
    assert frame.rendered() + text == _render_chatml_delta(turns[2:], is_first=False)
    assert text.count("<|image_pad|>") == 1
    assert "open app" not in text and "scroll" in text and "check" in text and skip == 2


def test_prefill_only_reuses_exact_text_and_image_order():
    from skydive_agent.llm.mlx_vlm_server import (
        _IncrementalKVSession,
        _PendingFrame,
        _Prompt,
        _render_chatml_delta,
    )

    class Layer:
        offset = 52

        def is_trimmable(self):
            return True

        def trim(self, n):
            self.offset -= n
            return n

    for prefix, key in (("check", "green"), ("compare", "green"), ("check", "blue")):
        frame = _PendingFrame("green", "check", 19, 15)
        cache = _IncrementalKVSession(kv_cache=[Layer()], next_pos=40, reply="seen",
                                      prompt=_Prompt(["p"], 17, 13), pending=frame, live_seq=7)
        body = [{"type": "text", "text": prefix}, {"type": "image"}, {"type": "image"}]
        turns = [{"role": "user", "content": "begin"}, {"role": "assistant", "content": "seen"},
                 {"role": "user", "content": body}]
        text, skip = cache.append_delta(turns, ["p", "a", "b"], [[], [], [key, "second"]])
        full = _render_chatml_delta(turns[2:], is_first=False)
        if prefix == "check" and key == "green":
            assert skip == 1 and frame.rendered() + text == full
        else:
            assert not skip and text == full
            assert cache.pending is None and cache.reply == "seen" and cache.live_seq == 7
            assert cache.cached_tokens == 19 and cache.next_pos == 15


def test_rejected_video_does_not_publish_alias():
    class Reject(_FakeVLMBackend):
        def ingest_video_frame(self, **kwargs):
            return {"ok": False, "reason": "stale_frame"}

    async def run():
        app = create_mlx_vlm_app(backend=Reject())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            ref = {"session_id": "s", "cache_key": "frame", "image_url": _sample_data_url()}
            url = "/v1/stream/frame"
            for seq in (-1, 1.2, "bad", True):
                assert (await client.post(url, json={**ref, "frame_seq": seq})).status_code == 400
            assert not (await client.post(url, json=ref)).json()["ok"]
            parts = [{"type": "image_url", "image_url": {"url": "cache://frame"}}]
            body = {"session_id": "s", "messages": [{"role": "user", "content": parts}]}
            chat = "/v1/chat/completions"
            assert (await client.post(chat, json=body)).status_code == 409
            mismatch = {"x-skydive-session-id": "other"}
            assert (await client.post(chat, json=body, headers=mismatch)).status_code == 400

    asyncio.run(run())


def test_live_ingest_is_bounded_and_cannot_resurrect_a_released_image():
    import threading

    entered, resume = threading.Event(), threading.Event()

    class Slow(_FakeVLMBackend):
        def ingest_video_frame(self, **kwargs):
            entered.set()
            assert resume.wait(2)
            return super().ingest_video_frame(**kwargs)

    async def run():
        backend = Slow()
        app = create_mlx_vlm_app(backend=backend)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            frame = {"session_id": "s", "cache_key": "frame", "image_url": _sample_data_url(),
                     "text_before_image": "read this"}
            url = "/v1/stream/frame"
            first = asyncio.create_task(client.post(url, json=frame))
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                busy = await asyncio.wait_for(client.post(url, json=frame), timeout=.5)
                assert busy.json() == {"ok": False, "reason": "model_busy"}
                release = asyncio.create_task(client.delete(
                    "/_dedup_session/s", headers={"x-skydive-session-id": "s"}
                ))
                await asyncio.sleep(0)
                assert not release.done()
            finally:
                resume.set()
            assert (await first).json()["ok"]
            assert backend.calls[-1]["text_before_image"] == "read this"
            assert (await release).status_code == 200
            parts = [{"type": "image_url", "image_url": {"url": "cache://frame"}}]
            body = {"session_id": "s", "messages": [{"role": "user", "content": parts}]}
            assert (await client.post("/v1/chat/completions", json=body)).status_code == 409

    asyncio.run(run())


def test_local_token_limit_marks_incomplete_output():
    import json

    import pytest

    class Limited(_FakeVLMBackend):
        def stream_chat(self, **kwargs):
            yield "click 120 7", None
            yield "", {"completion_tokens": kwargs["max_tokens"]}

    async def run():
        app = create_mlx_vlm_app(backend=Limited())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as http:
            prompts = [{"role": "user", "content": "click"}]
            payload = dict(messages=prompts, max_tokens=4)
            response = await http.post("/v1/chat/completions", json=payload)
            assert response.json()["choices"][0]["finish_reason"] == "length"
            chunks = await http.post("/v1/chat/completions", json=dict(payload, stream=True))
            choices = [
                choice for s in chunks.text.splitlines() if s.startswith("data: {")
                for choice in json.loads(s[6:])["choices"]
            ]
            assert choices[-1]["finish_reason"] == "length"
            llm = UnifiedDualModeLLM(LLMConfig(base_url="http://local/v1"), http_client=http)
            with pytest.raises(RuntimeError, match="Incomplete"):
                _ = [s async for s in llm.stream_fast_action(prompts)]
    asyncio.run(run())


def test_a_single_reupload_can_resolve_more_images_than_cache_capacity():
    """Inserting A must not evict B before this same request reads B and C."""
    import pytest

    from skydive_agent.llm.mlx_vlm_server import extract_multimodal_messages

    store = {}

    def read(*args):
        content = []
        for alias, color in args:
            url = "cache://" + alias
            if color:
                buf = io.BytesIO()
                Image.new("RGB", (8, 8), color).save(buf, "PNG")
                url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
            content.append({"type": "image_url", "image_url": {"url": url, "cache_key": alias}})
        return extract_multimodal_messages([{"role": "user", "content": content}], store, store_limit=2)

    read(("a", "red"), ("b", "blue"))
    read(("c", "green"))
    snapshot = dict(store)
    assert read(("a", None), ("b", None), ("c", None))[-1] == ["a"]
    assert read(("a", "red"), ("unknown", None))[-1] == ["unknown"]
    assert store == snapshot
    _, images, keys, missing = read(("a", "red"), ("b", None), ("c", None), ("a", None))
    assert not missing and len(store) == 2
    assert [im.getpixel((0, 0)) for im in images] == [(255, 0, 0), (0, 0, 255), (0, 128, 0), (255, 0, 0)]
    assert keys[0] == keys[-1] and len(set(keys)) == 3
    with pytest.raises(ValueError, match="missing image"):
        extract_multimodal_messages([{"content": [{"type": "image_url"}]}], store)


def test_archived_history_only_keeps_a_matching_system_message():
    from skydive_agent.llm.mlx_vlm_server import _IncrementalKVSession, _PendingFrame, _Prompt

    class Layer:
        offset = 200

        def is_trimmable(self):
            return True

        def trim(self, count):
            self.offset -= count
            return count

    layers = [Layer(), Layer()]
    cache = _IncrementalKVSession(
        kv_cache=layers, next_pos=142, system=_Prompt(["same"], 40, 40),
        prompt=_Prompt(["same", "old"], 150, 110), reply="old",
        pending=_PendingFrame("green", "ask", 160, 120), live_seq=9,
    )
    assert not cache.reuse_system(["new", "old"]) and cache.cached_tokens == 200
    assert cache.reuse_system(["same", "archived"])
    assert cache.prompt is cache.reply is cache.pending is None
    assert cache.live_seq == 9 and cache.next_pos == 40
    assert all(layer.offset == 40 for layer in layers)
    # Partial rewinds must never become the basis of a new generation.
    layers[1].offset -= 1
    assert not cache.reuse_system(["same", "next"])
