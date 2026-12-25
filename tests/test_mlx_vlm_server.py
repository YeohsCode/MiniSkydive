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

    def ingest_video_frame(self, *, image, image_key, session_id, frame_seq=0):
        self.calls.append({"video_frame_seq": frame_seq, "image_key": image_key, "session_id": session_id})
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
