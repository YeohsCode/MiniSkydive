import asyncio
import json

import httpx
import pytest

from skydive_agent.config import LLMConfig
from skydive_agent.llm.client import UnifiedDualModeLLM


def test_first_model_and_image_capability_probes_overlap():
    async def run():
        requested = []
        both_started = asyncio.Event()

        async def handler(request):
            requested.append(request.url.path)
            if len(requested) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            if request.url.path == "/_dedup_health":
                return httpx.Response(200, json={"image_dedup": True})
            return httpx.Response(200, json={"data": [{"id": "vision", "max_model_len": 8192}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            model = UnifiedDualModeLLM(LLMConfig(model="vision"), http_client=http)
            assert await model.detect_max_model_len() == 8192
            assert await model._ensure_dedup_probe()
            assert sorted(requested) == ["/_dedup_health", "/v1/models"]

    asyncio.run(run())


def test_qwen4_and_deepseek_dialects_toggle_thinking_correctly():
    qwen_llm = UnifiedDualModeLLM(LLMConfig(dialect="qwen4", model="Qwen4-35B-A3B"))
    q_fast = qwen_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert q_fast["stream"] is True
    assert q_fast["chat_template_kwargs"]["enable_thinking"] is False
    assert "thinking" not in q_fast

    q_ref = qwen_llm.build_low_reflect_payload([{"role": "user", "content": "reflect"}])
    assert q_ref["stream"] is False
    assert q_ref["reasoning_effort"] == "low"
    assert q_ref["chat_template_kwargs"]["enable_thinking"] is True
    assert q_ref["response_format"] == {"type": "json_object"}

    ds_llm = UnifiedDualModeLLM(LLMConfig(dialect="deepseek", model="vision-model-fast"))
    d_fast = ds_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert d_fast["stream"] is True
    assert d_fast["chat_template_kwargs"] == {"enable_thinking": False, "thinking_mode": "chat"}

    d_ref = ds_llm.build_low_reflect_payload([{"role": "user", "content": "reflect"}])
    assert d_ref["stream"] is False
    assert d_ref["temperature"] == 0.2
    assert d_ref["response_format"] == {"type": "json_object"}
    assert d_ref["chat_template_kwargs"] == {
        "enable_thinking": True,
        "thinking_mode": "thinking",
        "reasoning_effort": "low",
    }


def test_sse_stream_and_low_reflection_mock_transport():
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        if body["stream"]:
            sse = (
                'data: {"choices":[{"delta":{"content":"click 500 500\\n"}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":1024,"prompt_tokens_details":{"cached_tokens":900}}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "reasoning_content": "Checked screenshot",
                            "content": json.dumps({
                                "task_completed": True,
                                "should_continue": False,
                                "next_action_plan": "",
                                "reason": "ok",
                                "confidence": 0.95,
                            }),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 1400, "prompt_tokens_details": {"cached_tokens": 1024}},
            },
        )

    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        llm = UnifiedDualModeLLM(LLMConfig(dialect="qwen4"), http_client=http)
        chunks = [c async for c in llm.stream_fast_action([{"role": "user", "content": "x"}])]
        assert 0 <= llm.last_serialize_ms <= llm.last_headers_ms <= llm.last_ttft_ms
        assert llm.last_request_bytes > 0
        usage_fast = dict(llm.last_usage)
        ref = await llm.reflect_low_thinking([{"role": "user", "content": "y"}])
        assert 0 <= llm.last_serialize_ms <= llm.last_headers_ms
        assert llm.last_request_bytes > 0
        await http.aclose()
        return "".join(chunks), usage_fast, ref

    text, usage_fast, ref = asyncio.run(run())
    assert text == "click 500 500\n"
    assert usage_fast["prompt_tokens_details"]["cached_tokens"] == 900
    assert ref.usage["prompt_tokens_details"]["cached_tokens"] == 1024


def test_fast_stream_raises_on_error_after_partial_action():
    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(404)
        sse = (
            'data: {"choices":[{"delta":{"content":"click 100 2"}}]}\n\n'
            'data: {"error":{"message":"upstream failed"}}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            llm = UnifiedDualModeLLM(LLMConfig(), http_client=http)
            stream = llm.stream_fast_action([{"role": "user", "content": "x"}])
            assert await anext(stream) == "click 100 2"
            with pytest.raises(RuntimeError, match="Fast action LLM stream error"):
                await anext(stream)

    asyncio.run(run())
