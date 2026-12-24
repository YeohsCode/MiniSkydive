"""基于 Apple Silicon MLX (`mlx-vlm`) 的本地 OpenAI 兼容视觉大模型服务。

默认适配 `mlx-community/Qwen3-VL-4B-Instruct-4bit`：
- 提供 `/v1/models`、`/_dedup_health`、`/v1/chat/completions`（支持 SSE 流式与非流式 JSON）；
- 内置 `cache://<sha256>` 图片内存去重，与 `UnifiedDualModeLLM._compress_images` 无缝衔接；
- 启用 `VisionFeatureCache` 与按会话隔离的 `PromptCacheState`，加速多轮增量推理。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Protocol

from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

DEFAULT_MLX_VLM_REPO = "mlx-community/Qwen3-VL-4B-Instruct-4bit"
DEFAULT_MLX_VLM_LOCAL_DIR = ".local/models/qwen3-vl-4b-instruct-4bit"


@dataclass
class MLXVLMServerConfig:
    model: str = DEFAULT_MLX_VLM_REPO
    max_model_len: int = 32768
    vision_cache_size: int = 24
    image_store_limit: int = 64


class VLMBackend(Protocol):
    model_id: str
    max_model_len: int

    def stream_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        images: list[Image.Image],
        max_tokens: int,
        temperature: float,
        enable_thinking: bool,
        session_id: str,
    ) -> Iterator[tuple[str, dict[str, int] | None]]: ...


def resolve_default_model_path(explicit: str | None = None) -> str:
    """优先使用显式路径；未指定时优先复用仓库下已下载的本地 4-bit 权重目录。"""
    if explicit:
        return explicit
    local_dir = Path(DEFAULT_MLX_VLM_LOCAL_DIR)
    if local_dir.is_dir() and any(local_dir.glob("*.safetensors")):
        return str(local_dir)
    return DEFAULT_MLX_VLM_REPO


def extract_multimodal_messages(
    raw_messages: list[dict[str, Any]],
    image_store: dict[str, Image.Image],
    *,
    store_limit: int = 64,
) -> tuple[list[dict[str, Any]], list[Image.Image], list[str]]:
    """将 OpenAI 多模态 messages 转为 mlx-vlm 消息结构与 PIL Image 列表，同时支持 cache:// 去重。"""
    cleaned_msgs: list[dict[str, Any]] = []
    images: list[Image.Image] = []
    missing_keys: list[str] = []

    for msg in raw_messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str):
            cleaned_msgs.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            cleaned_msgs.append({"role": role, "content": ""})
            continue

        new_parts: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                new_parts.append({"type": "text", "text": str(part.get("text") or "")})
            elif ptype == "image_url":
                iu = part.get("image_url")
                url = iu.get("url") if isinstance(iu, dict) else None
                cache_key = iu.get("cache_key") if isinstance(iu, dict) else None
                if not isinstance(url, str):
                    continue
                if url.startswith("cache://"):
                    key = url.removeprefix("cache://")
                    img = image_store.get(key)
                    if img is None:
                        missing_keys.append(key)
                        continue
                    images.append(img)
                    new_parts.append({"type": "image"})
                elif url.startswith("data:image/"):
                    _, _, b64 = url.partition(",")
                    raw = base64.b64decode(b64)
                    img = Image.open(io.BytesIO(raw)).convert("RGB")
                    if isinstance(cache_key, str) and cache_key:
                        if len(image_store) >= store_limit and cache_key not in image_store:
                            oldest = next(iter(image_store))
                            image_store.pop(oldest, None)
                        image_store[cache_key] = img
                    images.append(img)
                    new_parts.append({"type": "image"})
        cleaned_msgs.append({"role": role, "content": new_parts if new_parts else ""})

    return cleaned_msgs, images, missing_keys


class MLXVLMBackend:
    """封装 mlx-vlm 0.8+ 模型加载、视觉特征缓存与按会话隔离的前缀 KV-cache。"""

    def __init__(self, cfg: MLXVLMServerConfig) -> None:
        import mlx_vlm

        self.cfg = cfg
        self.model_id = cfg.model
        self.max_model_len = cfg.max_model_len
        t0 = time.perf_counter()
        self.model, self.processor = mlx_vlm.load(cfg.model)
        self.model_config = getattr(self.model, "config", None)
        self.vision_cache = mlx_vlm.VisionFeatureCache(max_size=cfg.vision_cache_size)
        self._prompt_caches: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._mlx_vlm = mlx_vlm
        self.load_elapsed_s = time.perf_counter() - t0

    def _get_prompt_cache(self, session_id: str) -> Any:
        state = self._prompt_caches.get(session_id)
        if state is None:
            if len(self._prompt_caches) >= 8:
                oldest = next(iter(self._prompt_caches))
                self._prompt_caches.pop(oldest, None)
            state = self._mlx_vlm.PromptCacheState()
            self._prompt_caches[session_id] = state
        return state

    def stream_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        images: list[Image.Image],
        max_tokens: int,
        temperature: float,
        enable_thinking: bool,
        session_id: str,
    ) -> Iterator[tuple[str, dict[str, int] | None]]:
        with self._lock:
            prompt = self._mlx_vlm.apply_chat_template(
                self.processor,
                self.model_config,
                messages,
                add_generation_prompt=True,
                num_images=len(images),
                enable_thinking=enable_thinking,
            )
            cache_state = self._get_prompt_cache(session_id)
            usage: dict[str, int] | None = None
            for res in self._mlx_vlm.stream_generate(
                self.model,
                self.processor,
                prompt,
                image=images if images else None,
                max_tokens=max_tokens,
                temperature=temperature,
                enable_thinking=enable_thinking,
                vision_cache=self.vision_cache,
                prompt_cache_state=cache_state,
            ):
                piece = str(getattr(res, "text", "") or "")
                prompt_toks = getattr(res, "prompt_tokens", None)
                gen_toks = getattr(res, "generation_tokens", None)
                if isinstance(prompt_toks, int) and isinstance(gen_toks, int):
                    usage = {
                        "prompt_tokens": prompt_toks,
                        "completion_tokens": gen_toks,
                        "total_tokens": prompt_toks + gen_toks,
                    }
                if piece:
                    yield piece, None
            if usage is not None:
                yield "", usage


def create_mlx_vlm_app(
    cfg: MLXVLMServerConfig | None = None,
    *,
    backend: VLMBackend | None = None,
) -> Starlette:
    """创建本地 OpenAI 兼容的 MLX-VLM HTTP 服务（支持流式 SSE 与图片去重）。"""
    resolved_cfg = cfg or MLXVLMServerConfig(model=resolve_default_model_path())
    engine: VLMBackend = backend if backend is not None else MLXVLMBackend(resolved_cfg)
    image_store: dict[str, Image.Image] = {}

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "model": engine.model_id, "backend": "mlx-vlm"})

    async def dedup_health(_request: Request) -> JSONResponse:
        return JSONResponse({"image_dedup": True, "cached_images": len(image_store)})

    async def list_models(_request: Request) -> JSONResponse:
        return JSONResponse({
            "object": "list",
            "data": [
                {
                    "id": engine.model_id,
                    "object": "model",
                    "owned_by": "local-mlx-vlm",
                    "max_model_len": engine.max_model_len,
                }
            ],
        })

    async def chat_completions(request: Request) -> JSONResponse | StreamingResponse:
        body = await request.json()
        raw_messages = body.get("messages") or []
        stream = bool(body.get("stream", False))
        max_tokens = max(1, int(body.get("max_tokens") or 512))
        temperature = float(body.get("temperature") if body.get("temperature") is not None else 0.1)
        ct_kwargs = body.get("chat_template_kwargs") or {}
        enable_thinking = bool(ct_kwargs.get("enable_thinking", False))
        session_id = request.headers.get("x-skydive-session-id") or "default"

        cleaned_msgs, images, missing = extract_multimodal_messages(
            raw_messages, image_store, store_limit=resolved_cfg.image_store_limit
        )
        if missing:
            return JSONResponse({"error": "missing_cached_images", "missing_keys": missing}, status_code=409)

        req_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        if not stream:
            def _run_sync() -> tuple[str, dict[str, int]]:
                chunks: list[str] = []
                final_usage: dict[str, int] = {}
                for piece, u in engine.stream_chat(
                    messages=cleaned_msgs,
                    images=images,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    enable_thinking=enable_thinking,
                    session_id=session_id,
                ):
                    if piece:
                        chunks.append(piece)
                    if u:
                        final_usage = u
                return "".join(chunks), final_usage

            content, final_usage = await asyncio.to_thread(_run_sync)
            return JSONResponse({
                "id": req_id,
                "object": "chat.completion",
                "created": created,
                "model": engine.model_id,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": final_usage,
            })

        async def _sse_stream():
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, dict[str, int] | None] | None | BaseException] = asyncio.Queue()

            def _worker() -> None:
                try:
                    for item in engine.stream_chat(
                        messages=cleaned_msgs,
                        images=images,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        enable_thinking=enable_thinking,
                        session_id=session_id,
                    ):
                        loop.call_soon_threadsafe(queue.put_nowait, item)
                except BaseException as exc:  # pragma: no cover - error propagation
                    loop.call_soon_threadsafe(queue.put_nowait, exc)
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            threading.Thread(target=_worker, daemon=True).start()
            while True:
                item = await queue.get()
                if item is None:
                    yield "data: [DONE]\n\n"
                    break
                if isinstance(item, BaseException):
                    yield f"data: {json.dumps({'error': {'message': str(item)}}, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    break
                piece, usage = item
                if piece:
                    ev = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": engine.model_id,
                        "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if usage:
                    ev = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": engine.model_id,
                        "choices": [],
                        "usage": usage,
                    }
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(_sse_stream(), media_type="text/event-stream")

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/_dedup_health", dedup_health, methods=["GET"]),
            Route("/v1/models", list_models, methods=["GET"]),
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        ]
    )
