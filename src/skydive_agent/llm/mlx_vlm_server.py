"""基于 Apple Silicon MLX (`mlx-vlm`) 的本地 OpenAI 兼容视觉大模型服务（支持真正的多模态增量 KV-cache 与视频流预灌入）。

核心能力：
1. 绕过 `mlx_vlm.stream_generate` 的 `_apc_suffix_is_text_only` 限制，基于 `Qwen3-VL` 的
   `get_input_embeddings` + 3D M-RoPE `get_rope_index` 实现**真正的多模态增量 KV-cache 追加**：
   - 每新增 1 轮消息与 1 张新截图，仅对新增片段做增量 prefill，不再从头重算历史图像（O(1) 恒定耗时）；
   - 按会话隔离常驻 `kv_cache`，超过 `max_kv_tokens` 时自动安全重置。
2. 提供 `POST /v1/stream/frame` 实时视频流预灌入端点：
   - 桌面视频流线程在动作执行/等待间隙检测到画面变化时，将最新帧提前增量 prefill 进常驻 `kv_cache`；
   - 下一轮 `/v1/chat/completions` 若携带已预灌入的同一帧，则直接跳过图像编码与 prefill。
3. 提供 `/v1/models`、`/_dedup_health`（`cache://<sha256>` 图片去重）与 `/v1/chat/completions`（SSE 流式与非流式 JSON）。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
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
    max_kv_tokens: int = 16384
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
        image_keys: list[str],
        max_tokens: int,
        temperature: float,
        enable_thinking: bool,
        session_id: str,
    ) -> Iterator[tuple[str, dict[str, int] | None]]: ...

    def ingest_video_frame(
        self,
        *,
        image: Image.Image,
        image_key: str,
        session_id: str,
        frame_seq: int = 0,
    ) -> dict[str, Any]: ...


def resolve_default_model_path(explicit: str | None = None) -> str:
    """优先使用显式路径；未指定时优先复用仓库下已下载的本地 4-bit 权重目录。"""
    if explicit:
        return explicit
    local_dir = Path(DEFAULT_MLX_VLM_LOCAL_DIR)
    if local_dir.is_dir() and any(local_dir.glob("*.safetensors")):
        return str(local_dir)
    return DEFAULT_MLX_VLM_REPO


def _msg_fingerprint(msg: dict[str, Any], img_keys_slice: list[str]) -> str:
    """为单条标准化消息生成稳定指纹，用于判断本轮是否为严格前缀追加。"""
    payload = {"role": msg.get("role"), "content": msg.get("content"), "img_keys": img_keys_slice}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]


def _render_chatml_delta(messages: list[dict[str, Any]], *, is_first: bool, add_generation_prompt: bool = True) -> str:
    """将新增消息片段渲染为 Qwen3-VL ChatML 增量字符串（与官方 chat_template 对齐）。"""
    parts: list[str] = []
    if not is_first:
        parts.append("<|im_end|>\n")
    for msg in messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        body_parts: list[str] = []
        if isinstance(content, str):
            body_parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "image":
                    body_parts.append("<|vision_start|><|image_pad|><|vision_end|>")
                elif item.get("type") == "text":
                    body_parts.append(str(item.get("text") or ""))
        parts.append(f"<|im_start|>{role}\n{''.join(body_parts)}<|im_end|>\n")
    if add_generation_prompt:
        parts.append("<|im_start|>assistant\n")
    return "".join(parts)


def extract_multimodal_messages(
    raw_messages: list[dict[str, Any]],
    image_store: dict[str, Image.Image],
    *,
    store_limit: int = 64,
) -> tuple[list[dict[str, Any]], list[Image.Image], list[str], list[str]]:
    """将 OpenAI 多模态 messages 转为标准结构、PIL Image 列表与图像 hash 列表，同时支持 cache:// 去重。"""
    cleaned_msgs: list[dict[str, Any]] = []
    images: list[Image.Image] = []
    image_keys: list[str] = []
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
                    image_keys.append(key)
                    new_parts.append({"type": "image"})
                elif url.startswith("data:image/"):
                    _, _, b64 = url.partition(",")
                    raw = base64.b64decode(b64)
                    img = Image.open(io.BytesIO(raw)).convert("RGB")
                    key = (
                        cache_key
                        if isinstance(cache_key, str) and cache_key
                        else hashlib.sha256(raw).hexdigest()[:24]
                    )
                    if len(image_store) >= store_limit and key not in image_store:
                        oldest = next(iter(image_store))
                        image_store.pop(oldest, None)
                    image_store[key] = img
                    images.append(img)
                    image_keys.append(key)
                    new_parts.append({"type": "image"})
        cleaned_msgs.append({"role": role, "content": new_parts if new_parts else ""})

    return cleaned_msgs, images, image_keys, missing_keys


@dataclass
class _IncrementalKVSession:
    """单个会话的常驻多模态 KV-cache 状态（支持 3D M-RoPE 连续偏移与视频流帧预灌入）。"""

    kv_cache: Any = None
    next_pos: int = 0
    committed_fps: list[str] = field(default_factory=list)
    preloaded_video_keys: set[str] = field(default_factory=set)
    video_frames_ingested: int = 0
    in_assistant_turn: bool = False

    def reset(self, lm: Any) -> None:
        from mlx_vlm.models.cache import make_prompt_cache

        self.kv_cache = make_prompt_cache(lm)
        self.next_pos = 0
        self.committed_fps.clear()
        self.preloaded_video_keys.clear()
        self.in_assistant_turn = False

    @property
    def cached_tokens(self) -> int:
        if not self.kv_cache or self.kv_cache[0] is None:
            return 0
        off = getattr(self.kv_cache[0], "offset", 0)
        return int(off.item()) if hasattr(off, "item") else int(off)


class MLXVLMBackend:
    """封装 Qwen3-VL / mlx-vlm 的多模态增量 KV-cache 推理与后台视频流预灌入。"""

    def __init__(self, cfg: MLXVLMServerConfig) -> None:
        import mlx_vlm

        self.cfg = cfg
        self.model_id = cfg.model
        self.max_model_len = cfg.max_model_len
        t0 = time.perf_counter()
        self.model, self.processor = mlx_vlm.load(cfg.model)
        self.model_config = getattr(self.model, "config", None)
        self.lm = self.model.language_model
        self._lock = threading.Lock()
        self._sessions: dict[str, _IncrementalKVSession] = {}
        self._eos_ids = self._collect_eos_ids()
        self._supports_mrope_incremental = hasattr(self.model, "get_input_embeddings") and hasattr(
            self.lm, "get_rope_index"
        )
        self.load_elapsed_s = time.perf_counter() - t0

    def _collect_eos_ids(self) -> set[int]:
        eos: set[int] = set()
        tok = self.processor.tokenizer
        if isinstance(getattr(tok, "eos_token_id", None), int):
            eos.add(int(tok.eos_token_id))
        eid = getattr(self.model_config, "eos_token_id", None)
        if isinstance(eid, list):
            eos.update(int(x) for x in eid)
        elif isinstance(eid, int):
            eos.add(int(eid))
        im_end = tok.convert_tokens_to_ids("<|im_end|>")
        if isinstance(im_end, int) and im_end >= 0:
            eos.add(im_end)
        return eos

    def _get_session(self, session_id: str) -> _IncrementalKVSession:
        sess = self._sessions.get(session_id)
        if sess is None:
            if len(self._sessions) >= 8:
                oldest = next(iter(self._sessions))
                self._sessions.pop(oldest, None)
            sess = _IncrementalKVSession()
            sess.reset(self.lm)
            self._sessions[session_id] = sess
        return sess

    def _prefill_delta(
        self,
        sess: _IncrementalKVSession,
        prompt_str: str,
        images: list[Image.Image] | None,
    ) -> tuple[Any, int]:
        """将增量文本与（可选）新增图像直接追加进常驻 kv_cache，返回末位 logits 与新增 token 数。"""
        import mlx.core as mx
        from mlx_vlm.utils import prepare_inputs

        inputs = prepare_inputs(
            self.processor,
            images=images if images else None,
            prompts=prompt_str,
            image_token_index=self.model_config.image_token_index,
        )
        input_ids = inputs["input_ids"]
        pixel_values = inputs.get("pixel_values")
        image_grid_thw = inputs.get("image_grid_thw")
        mask = inputs.get("attention_mask")

        emb = self.model.get_input_embeddings(input_ids, pixel_values, image_grid_thw=image_grid_thw)
        pos_ids, _ = self.lm.get_rope_index(input_ids, image_grid_thw, None, mask)
        pos_ids = pos_ids + sess.next_pos
        sess.next_pos = int(mx.max(pos_ids).item()) + 1

        out = self.lm(
            input_ids,
            inputs_embeds=emb.inputs_embeds,
            mask=None,
            cache=sess.kv_cache,
            visual_pos_masks=emb.visual_pos_masks,
            deepstack_visual_embeds=emb.deepstack_visual_embeds,
            position_ids=pos_ids,
        )
        logits = out.logits[:, -1, :]
        mx.eval(logits)
        return logits, int(input_ids.shape[-1])

    def ingest_video_frame(
        self,
        *,
        image: Image.Image,
        image_key: str,
        session_id: str,
        frame_seq: int = 0,
    ) -> dict[str, Any]:
        """实时视频流后台预灌入：在模型空闲时将最新变化的桌面帧增量写入常驻 KV-cache。"""
        if not self._supports_mrope_incremental:
            return {"ok": False, "reason": "incremental_kv_unsupported"}
        acquired = self._lock.acquire(blocking=False)
        if not acquired:
            return {"ok": False, "reason": "model_busy"}
        try:
            sess = self._get_session(session_id)
            if not sess.committed_fps:
                return {"ok": False, "reason": "session_not_initialized"}
            if image_key in sess.preloaded_video_keys:
                return {"ok": True, "skipped": True, "cached_tokens": sess.cached_tokens}
            if sess.cached_tokens >= self.cfg.max_kv_tokens - 1024:
                return {"ok": False, "reason": "kv_budget_full", "cached_tokens": sess.cached_tokens}

            t0 = time.perf_counter()
            prefix = "<|im_end|>\n" if sess.in_assistant_turn else ""
            sess.in_assistant_turn = False
            delta_prompt = (
                f"{prefix}<|im_start|>user\n[LIVE VIDEO FRAME seq={frame_seq}] "
                "<|vision_start|><|image_pad|><|vision_end|><|im_end|>\n"
            )
            _, added = self._prefill_delta(sess, delta_prompt, [image])
            sess.preloaded_video_keys.add(image_key)
            sess.video_frames_ingested += 1
            return {
                "ok": True,
                "added_tokens": added,
                "cached_tokens": sess.cached_tokens,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "video_frames_ingested": sess.video_frames_ingested,
            }
        finally:
            self._lock.release()

    def stream_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        images: list[Image.Image],
        image_keys: list[str],
        max_tokens: int,
        temperature: float,
        enable_thinking: bool,
        session_id: str,
    ) -> Iterator[tuple[str, dict[str, int] | None]]:
        import mlx.core as mx

        with self._lock:
            sess = self._get_session(session_id)

            # 为每条消息切分对应的图像与指纹，判断能否做严格增量 KV 追加
            msg_imgs: list[list[Image.Image]] = []
            msg_keys: list[list[str]] = []
            msg_fps: list[str] = []
            cursor = 0
            for msg in messages:
                content = msg.get("content")
                n_img = (
                    sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image")
                    if isinstance(content, list)
                    else 0
                )
                sub_imgs = images[cursor : cursor + n_img]
                sub_keys = image_keys[cursor : cursor + n_img]
                cursor += n_img
                msg_imgs.append(sub_imgs)
                msg_keys.append(sub_keys)
                msg_fps.append(_msg_fingerprint(msg, sub_keys))

            is_append = (
                self._supports_mrope_incremental
                and len(sess.committed_fps) > 0
                and len(msg_fps) > len(sess.committed_fps)
                and msg_fps[: len(sess.committed_fps)] == sess.committed_fps
                and sess.cached_tokens < self.cfg.max_kv_tokens
            )

            if not is_append:
                sess.reset(self.lm)
                delta_msgs = messages
                delta_imgs = list(images)
                is_first = True
                cached_before = 0
            else:
                start_idx = len(sess.committed_fps)
                # 跳过已经生成在 kv_cache 里的上一条 assistant 回复（如果紧跟在后面）
                if (
                    sess.in_assistant_turn
                    and start_idx < len(messages)
                    and messages[start_idx].get("role") == "assistant"
                ):
                    sess.committed_fps.append(msg_fps[start_idx])
                    start_idx += 1
                delta_msgs = messages[start_idx:]
                delta_imgs = []
                # 如果某张新图已由后台实时视频流预灌入 kv_cache，则本轮跳过该图编码，只发文本引用
                filtered_delta_msgs: list[dict[str, Any]] = []
                for m_idx, m in enumerate(delta_msgs, start=start_idx):
                    m_keys = msg_keys[m_idx]
                    m_imgs = msg_imgs[m_idx]
                    if m_keys and all(k in sess.preloaded_video_keys for k in m_keys) and isinstance(m.get("content"), list):
                        text_only_parts = [
                            p for p in m["content"] if not (isinstance(p, dict) and p.get("type") == "image")
                        ]
                        text_only_parts.insert(0, {"type": "text", "text": "[Using live video frame already in KV cache]\n"})
                        filtered_delta_msgs.append({"role": m["role"], "content": text_only_parts})
                    else:
                        filtered_delta_msgs.append(m)
                        delta_imgs.extend(m_imgs)
                delta_msgs = filtered_delta_msgs
                is_first = not sess.in_assistant_turn
                cached_before = sess.cached_tokens

            delta_prompt = _render_chatml_delta(delta_msgs, is_first=is_first, add_generation_prompt=True)
            logits, added_tokens = self._prefill_delta(sess, delta_prompt, delta_imgs)
            sess.committed_fps = list(msg_fps)
            sess.in_assistant_turn = True

            # 逐 token 流式解码（贪心或温度采样），并将生成 token 同步保留在常驻 kv_cache 中
            def _sample(step_logits: Any) -> int:
                if temperature <= 0.05:
                    t = mx.argmax(step_logits, axis=-1)
                else:
                    t = mx.random.categorical(step_logits / temperature)
                mx.eval(t)
                return int(t.item())

            tok_id = _sample(logits)
            gen_ids: list[int] = []
            prev_text = ""
            for _ in range(max_tokens):
                if tok_id in self._eos_ids:
                    break
                gen_ids.append(tok_id)
                full_text = self.processor.tokenizer.decode(gen_ids, skip_special_tokens=True)
                piece = full_text[len(prev_text) :]
                if piece:
                    prev_text = full_text
                    yield piece, None

                step_ids = mx.array([[tok_id]], dtype=mx.int32)
                step_pos = mx.full((3, 1, 1), sess.next_pos, dtype=mx.int32)
                sess.next_pos += 1
                step_out = self.lm(step_ids, cache=sess.kv_cache, position_ids=step_pos)
                tok_id = _sample(step_out.logits[:, -1, :])

            usage = {
                "prompt_tokens": cached_before + added_tokens,
                "completion_tokens": len(gen_ids),
                "total_tokens": cached_before + added_tokens + len(gen_ids),
                "prompt_tokens_details": {"cached_tokens": cached_before},
            }
            yield "", usage


def create_mlx_vlm_app(
    cfg: MLXVLMServerConfig | None = None,
    *,
    backend: VLMBackend | None = None,
) -> Starlette:
    """创建本地 OpenAI 兼容的 MLX-VLM HTTP 服务（支持增量 KV-cache、流式 SSE 与实时视频帧预灌入）。"""
    resolved_cfg = cfg or MLXVLMServerConfig(model=resolve_default_model_path())
    engine: VLMBackend = backend if backend is not None else MLXVLMBackend(resolved_cfg)
    image_store: dict[str, Image.Image] = {}

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "model": engine.model_id, "backend": "mlx-vlm-incremental-kv"})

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

    async def stream_frame(request: Request) -> JSONResponse:
        """实时视频流帧预灌入端点：在主模型空闲间隙将变化帧提前写入常驻 KV-cache。"""
        body = await request.json()
        session_id = str(body.get("session_id") or request.headers.get("x-skydive-session-id") or "default")
        frame_seq = int(body.get("frame_seq") or 0)
        url = str(body.get("image_url") or "")
        if not url.startswith("data:image/"):
            return JSONResponse({"ok": False, "error": "invalid_image_url"}, status_code=400)
        _, _, b64 = url.partition(",")
        raw = base64.b64decode(b64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        key = str(body.get("cache_key") or hashlib.sha256(url.encode("ascii")).hexdigest()[:24])
        if len(image_store) >= resolved_cfg.image_store_limit and key not in image_store:
            image_store.pop(next(iter(image_store)), None)
        image_store[key] = img
        res = await asyncio.to_thread(
            engine.ingest_video_frame,
            image=img,
            image_key=key,
            session_id=session_id,
            frame_seq=frame_seq,
        )
        return JSONResponse(res)

    async def chat_completions(request: Request) -> JSONResponse | StreamingResponse:
        body = await request.json()
        raw_messages = body.get("messages") or []
        stream = bool(body.get("stream", False))
        max_tokens = max(1, int(body.get("max_tokens") or 512))
        temperature = float(body.get("temperature") if body.get("temperature") is not None else 0.1)
        ct_kwargs = body.get("chat_template_kwargs") or {}
        enable_thinking = bool(ct_kwargs.get("enable_thinking", False))
        session_id = request.headers.get("x-skydive-session-id") or "default"

        cleaned_msgs, images, image_keys, missing = extract_multimodal_messages(
            raw_messages, image_store, store_limit=resolved_cfg.image_store_limit
        )
        if missing:
            return JSONResponse({"error": "missing_cached_images", "missing_keys": missing}, status_code=409)

        req_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        if not stream:
            def _run_sync() -> tuple[str, dict[str, Any]]:
                chunks: list[str] = []
                final_usage: dict[str, Any] = {}
                for piece, u in engine.stream_chat(
                    messages=cleaned_msgs,
                    images=images,
                    image_keys=image_keys,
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
            queue: asyncio.Queue[tuple[str, dict[str, Any] | None] | None | BaseException] = asyncio.Queue()

            def _worker() -> None:
                try:
                    for item in engine.stream_chat(
                        messages=cleaned_msgs,
                        images=images,
                        image_keys=image_keys,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        enable_thinking=enable_thinking,
                        session_id=session_id,
                    ):
                        loop.call_soon_threadsafe(queue.put_nowait, item)
                except BaseException as exc:  # pragma: no cover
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
            Route("/v1/stream/frame", stream_frame, methods=["POST"]),
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        ]
    )
