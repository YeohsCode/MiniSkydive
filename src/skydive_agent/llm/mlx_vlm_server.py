"""Qwen3-VL MLX inference with session-scoped image references and reusable prompt prefixes.

A matching prefix saves prefill work. Decode still attends to the accumulated context.
The optional frame endpoint requires a separate video producer.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import json
import threading
import time
import uuid
from collections import ChainMap
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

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
        text_before_image: str = "",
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


ImageStore = dict[tuple[str, str], tuple[str, Image.Image]]


def _remember(store: ImageStore, slot: tuple[str, str], value: tuple[str, Image.Image], limit: int) -> None:
    if limit <= 0:
        return
    if len(store) >= limit and slot not in store:
        store.pop(next(iter(store)))
    store[slot] = value


def _decode_image(
    store: Mapping[tuple[str, str], tuple[str, Image.Image]], session: str, url: str, alias: str | None,
) -> tuple[str, Image.Image]:
    # A client-provided name is a per-session lookup alias, never evidence of
    # image identity. The stream and chat routes use the same content key.
    key = hashlib.sha256(url.encode("ascii")).hexdigest()[:24]
    slot = (session, alias or key)
    if slot in store and store[slot][0] == key:
        return store[slot]
    raw = base64.b64decode(url.partition(",")[2], validate=True)
    with Image.open(io.BytesIO(raw)) as decoded:
        image = decoded.convert("RGB")
    return key, image


def extract_multimodal_messages(
    raw_messages: list[dict[str, Any]],
    image_store: ImageStore,
    *,
    session_id: str = "default",
    store_limit: int = 64,
) -> tuple[list[dict[str, Any]], list[Image.Image], list[str], list[str]]:
    """将 OpenAI 多模态 messages 转为标准结构、PIL Image 列表与图像 hash 列表，同时支持 cache:// 去重。"""
    cleaned_msgs: list[dict[str, Any]] = []
    images: list[Image.Image] = []
    image_keys: list[str] = []
    missing_keys: list[str] = []
    # Uploading a missing early image must not evict a later cache:// reference
    # from the same request. Resolve against the old store plus staged uploads.
    pending: ImageStore = {}
    available = ChainMap(pending, image_store)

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
                    raise ValueError("missing image_url")
                if url.startswith("cache://"):
                    alias = url.removeprefix("cache://")
                    pair = available.get((session_id, alias))
                    if pair is None:
                        missing_keys.append(alias)
                        continue
                    key, img = pair
                elif url.startswith("data:image/"):
                    alias = cache_key if isinstance(cache_key, str) else None
                    key, img = _decode_image(available, session_id, url, alias)
                    pending[session_id, alias or key] = key, img
                else:
                    raise ValueError("expected inline image or cache reference")
                images.append(img)
                image_keys.append(key)
                new_parts.append({"type": "image"})
        cleaned_msgs.append({"role": role, "content": new_parts if new_parts else ""})

    if not missing_keys:
        for slot, value in pending.items():
            _remember(image_store, slot, value, store_limit)
    return cleaned_msgs, images, image_keys, missing_keys


@dataclass(frozen=True)
class _Prompt:
    fingerprints: list[str]
    tokens: int
    next_pos: int


@dataclass(frozen=True)
class _PendingFrame:
    """Everything after the generated reply is provisional until chat confirms it."""

    key: str
    text_before_image: str
    tokens_before: int
    pos_before: int

    def rendered(self) -> str:
        return ("<|im_end|>\n<|im_start|>user\n" + self.text_before_image
                + "<|vision_start|><|image_pad|><|vision_end|>")

    def matches(self, message: dict[str, Any], keys: list[str]) -> bool:
        if keys[:1] != [self.key] or not isinstance(message["content"], list):
            return False
        text = ""
        for part in message["content"]:
            if part["type"] == "image":
                return text == self.text_before_image
            text += part.get("text") or ""
        return False


@dataclass
class _IncrementalKVSession:
    """The checkpoint ends immediately after the assistant generation header."""

    kv_cache: Any = None
    next_pos: int = 0
    prompt: _Prompt | None = None
    system: _Prompt | None = None
    reply: str | None = None
    pending: _PendingFrame | None = None
    live_seq: int = 0
    video_frames_ingested: int = 0

    def reset(self, lm: Any) -> None:
        from mlx_vlm.models.cache import make_prompt_cache

        self.kv_cache = make_prompt_cache(lm)
        self.next_pos = 0
        self.prompt = self.system = self.reply = self.pending = None

    def _trim_to(self, tokens: int, next_pos: int) -> bool:
        """Token offsets and multimodal position IDs advance by different amounts."""
        current = self.cached_tokens
        n = current - tokens
        if not self.kv_cache or n < 0 or not all(
            getattr(layer, "is_trimmable", lambda: False)() and int(getattr(layer, "offset", -1)) == current
            for layer in self.kv_cache
        ):
            return False
        if n and not all(layer.trim(n) == n for layer in self.kv_cache):
            return False
        self.next_pos = next_pos
        self.pending = None
        return all(int(layer.offset) == tokens for layer in self.kv_cache)

    def discard_frame(self) -> bool:
        return self.pending is None or self._trim_to(self.pending.tokens_before, self.pending.pos_before)

    def rewind(self) -> bool:
        """Discard generated tokens and any unconfirmed video prefill."""
        self.reply = None
        checkpoint = self.prompt or self.system
        return checkpoint is not None and self._trim_to(checkpoint.tokens, checkpoint.next_pos)

    def reuse_system(self, fingerprints: list[str]) -> bool:
        """Pruning old images changes the history. Reuse only the validated text header."""
        if not self.system or self.system.fingerprints != fingerprints[:1]:
            return False
        if not self._trim_to(self.system.tokens, self.system.next_pos):
            return False
        self.prompt = self.reply = None
        return True

    def append_delta(
        self, messages: list[dict[str, Any]], fps: list[str], keys: list[list[str]],
    ) -> tuple[str, int] | None:
        """Return the delta and number of historical images to skip, or request a cold prefill."""
        if not self.prompt:
            return None
        prefix = self.prompt.fingerprints
        i = len(prefix)
        if len(fps) <= i + 1 or fps[:i] != prefix or messages[i]["role"] != "assistant":
            return None
        previous = messages[i]["content"]
        if not isinstance(previous, str) or messages[i + 1]["role"] != "user":
            return None
        skip = sum(map(len, keys[:i]))
        tail = messages[i + 1:]
        if self.reply != previous:
            # Normalization, an interrupted action, or new evidence changed the tail.
            # Replay only authoritative text under the cached assistant header.
            if not self.rewind():
                return None
            return previous + _render_chatml_delta(tail, is_first=False), skip
        rendered = _render_chatml_delta(tail, is_first=False)
        if self.pending:
            prefix = self.pending.rendered()
            if self.pending.matches(tail[0], keys[i + 1]) and rendered.startswith(prefix):
                return rendered[len(prefix):], skip + 1
            if not self.discard_frame():
                return None
        return rendered, skip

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

    def release_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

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
        *,
        system: tuple[str, str] | None = None,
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
        if system is not None and not sess.cached_tokens:
            # Check the actual tokenizer boundary, including the system end
            # delimiter. Never cache a user token or a multimodal position
            # under the system message's fingerprint.
            fingerprint, header = system
            ids = self.processor.tokenizer.encode(header, add_special_tokens=False)
            count = len(ids)
            if (0 < count <= self.cfg.max_kv_tokens and count < input_ids.shape[-1]
                    and input_ids[0, :count].tolist() == ids):
                following = int(mx.max(pos_ids[..., :count]).item()) + 1
                sess.system = _Prompt([fingerprint], count, following)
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
        text_before_image: str = "",
    ) -> dict[str, Any]:
        """实时视频流后台预灌入：在模型空闲时将最新变化的桌面帧增量写入常驻 KV-cache。"""
        if not self._supports_mrope_incremental:
            return {"ok": False, "reason": "incremental_kv_unsupported"}
        acquired = self._lock.acquire(blocking=False)
        if not acquired:
            return {"ok": False, "reason": "model_busy"}
        try:
            sess = self._sessions.get(session_id)
            if sess is None or sess.prompt is None or sess.reply is None:
                return {"ok": False, "reason": "session_not_initialized"}
            if frame_seq < 0 or (sess.live_seq and frame_seq <= sess.live_seq):
                return {"ok": False, "reason": "stale_frame"}
            if (sess.pending and image_key == sess.pending.key
                    and text_before_image == sess.pending.text_before_image):
                sess.live_seq = frame_seq or sess.live_seq
                return {"ok": True, "skipped": True, "cached_tokens": sess.cached_tokens}
            if not sess.discard_frame():
                sess.reset(self.lm)
                return {"ok": False, "reason": "frame_rollback_failed"}
            if sess.cached_tokens >= self.cfg.max_kv_tokens - 1024:
                return {"ok": False, "reason": "kv_budget_full", "cached_tokens": sess.cached_tokens}

            t0 = time.perf_counter()
            pending = _PendingFrame(image_key, text_before_image, sess.cached_tokens, sess.next_pos)
            _, added = self._prefill_delta(sess, pending.rendered(), [image])
            sess.pending = pending
            if sess.cached_tokens > self.cfg.max_kv_tokens:
                if not sess.discard_frame():
                    sess.reset(self.lm)
                return {"ok": False, "reason": "kv_budget_full", "cached_tokens": sess.cached_tokens}
            sess.live_seq = frame_seq or sess.live_seq
            sess.video_frames_ingested += 1
            return {
                "ok": True,
                "added_tokens": added,
                "cached_tokens": sess.cached_tokens,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "video_frames_ingested": sess.video_frames_ingested,
            }
        except BaseException:
            self._sessions.pop(session_id, None)
            raise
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
    ) -> Iterator[tuple[str, dict[str, Any] | None]]:
        with self._lock:
            sess = self._get_session(session_id)

            try:
                yield from self._decode(
                    sess, messages, images, image_keys, max_tokens, temperature
                )
            except BaseException:
                # Neither failed prefill nor partly emitted output is reusable.
                self._sessions.pop(session_id, None)
                raise

    def _decode(
        self, sess: _IncrementalKVSession, messages: list[dict[str, Any]], images: list[Image.Image],
        image_keys: list[str], max_tokens: int, temperature: float,
    ) -> Iterator[tuple[str, dict[str, Any] | None]]:
        import mlx.core as mx

        msg_keys: list[list[str]] = []
        cursor = 0
        for msg in messages:
            content = msg["content"]
            n = sum(p.get("type") == "image" for p in content) if isinstance(content, list) else 0
            msg_keys.append(image_keys[cursor:cursor + n])
            cursor += n
        if cursor != len(images) or cursor != len(image_keys):
            raise ValueError("Mismatch between image placeholders, keys and images")
        fps = [_msg_fingerprint(m, k) for m, k in zip(messages, msg_keys)]
        delta = sess.append_delta(messages, fps, msg_keys) if self._supports_mrope_incremental else None
        system = None
        if delta is None:
            plain_system = (
                self._supports_mrope_incremental and len(messages) > 1
                and messages[0]["role"] == "system" and isinstance(messages[0]["content"], str)
                and messages[1]["role"] == "user" and "<|" not in messages[0]["content"]
            )
            if plain_system and sess.reuse_system(fps):
                delta = _render_chatml_delta(messages[1:], is_first=True), 0
            else:
                if sess.cached_tokens:
                    sess.reset(self.lm)
                if plain_system:
                    system = fps[0], _render_chatml_delta(messages[:1], is_first=True, add_generation_prompt=False)
                delta = _render_chatml_delta(messages, is_first=True), 0
        text, skip = delta
        cached_before = sess.cached_tokens
        logits, added_tokens = self._prefill_delta(sess, text, images[skip:], system=system)
        checkpoint = _Prompt(fps, sess.cached_tokens, sess.next_pos)
        sess.pending = None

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
            if piece and not full_text.endswith("\ufffd"):
                prev_text = full_text
                yield piece, None

            step_ids = mx.array([[tok_id]], dtype=mx.int32)
            step_pos = mx.full((3, 1, 1), sess.next_pos, dtype=mx.int32)
            sess.next_pos += 1
            step_out = self.lm(step_ids, cache=sess.kv_cache, position_ids=step_pos)
            tok_id = _sample(step_out.logits[:, -1, :])

        if checkpoint.tokens <= self.cfg.max_kv_tokens:
            sess.prompt = checkpoint
            # A decoded string can hide a skipped special token or an unfinished
            # byte sequence. Force a text replay when it cannot represent the KV tail.
            exact = self.processor.tokenizer.encode(prev_text, add_special_tokens=False) == gen_ids
            sess.reply = prev_text if exact else None
        # Keep the last complete prompt within budget, even for a long next
        # turn. Rewinding preserves the expensive image prefix on later requests.
        if sess.cached_tokens > self.cfg.max_kv_tokens and not sess.rewind():
            sess.reset(self.lm)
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
    image_store: ImageStore = {}
    # The engine is single-writer. Do not build a FIFO of stale frames or
    # let the last in-flight prefill repopulate a released session.
    frame_io = asyncio.Lock()
    if resolved_cfg.image_store_limit < 1:
        raise ValueError("image_store_limit must be positive")

    async def release(request: Request) -> JSONResponse:
        sid = request.path_params["session_id"]
        if request.headers.get("x-skydive-session-id") != sid:
            return JSONResponse({"error": "session_mismatch"}, status_code=400)
        async with frame_io:
            for slot in list(image_store):
                if slot[0] == sid:
                    del image_store[slot]
            if hasattr(engine, "release_session"):
                await asyncio.to_thread(engine.release_session, sid)
        return JSONResponse({"ok": True})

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
        header = request.headers.get("x-skydive-session-id")
        session_id = str(body.get("session_id") or header or "default")
        if header and session_id != header:
            return JSONResponse({"error": "session_mismatch"}, status_code=400)
        frame_seq = body.get("frame_seq", 0)
        if type(frame_seq) is not int or frame_seq < 0:
            return JSONResponse({"ok": False, "error": "invalid_frame_seq"}, status_code=400)
        prefix = body.get("text_before_image", "")
        if not isinstance(prefix, str):
            return JSONResponse({"ok": False, "error": "invalid_text_prefix"}, status_code=400)
        url = str(body.get("image_url") or "")
        if not url.startswith("data:image/"):
            return JSONResponse({"ok": False, "error": "invalid_image_url"}, status_code=400)
        if frame_io.locked():
            return JSONResponse({"ok": False, "reason": "model_busy"})
        async with frame_io:
            try:
                # Never replace a chat alias with a rejected or out-of-order frame.
                key, img = await asyncio.to_thread(_decode_image, {}, session_id, url, None)
            except (ValueError, OSError, binascii.Error):
                return JSONResponse({"ok": False, "error": "invalid_image_url"}, status_code=400)
            res = await asyncio.to_thread(
                engine.ingest_video_frame,
                image=img,
                image_key=key,
                session_id=session_id,
                frame_seq=frame_seq,
                **({"text_before_image": prefix} if prefix else {}),
            )
            if res.get("ok"):
                slot = (session_id, str(body.get("cache_key") or key))
                _remember(image_store, slot, (key, img), resolved_cfg.image_store_limit)
        return JSONResponse(res)

    async def chat_completions(request: Request) -> JSONResponse | StreamingResponse:
        body = await request.json()
        raw_messages = body.get("messages") or []
        stream = bool(body.get("stream", False))
        max_tokens = max(1, int(body.get("max_tokens") or 512))
        temperature = float(body.get("temperature") if body.get("temperature") is not None else 0.1)
        ct_kwargs = body.get("chat_template_kwargs") or {}
        enable_thinking = bool(ct_kwargs.get("enable_thinking", False))
        header = request.headers.get("x-skydive-session-id")
        session_id = str(body.get("session_id") or header or "default")
        if header and session_id != header:
            return JSONResponse({"error": "session_mismatch"}, status_code=400)

        try:
            cleaned_msgs, images, image_keys, missing = extract_multimodal_messages(
                raw_messages, image_store, session_id=session_id, store_limit=resolved_cfg.image_store_limit
            )
        except (ValueError, OSError, binascii.Error):
            return JSONResponse({"error": "invalid_image_url"}, status_code=400)
        if missing:
            return JSONResponse({"error": "missing_cached_images", "missing_keys": missing}, status_code=409)

        req_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        def finish_reason(usage: dict[str, Any]) -> str:
            # A token limit may leave the final GUI command incomplete.
            return "length" if usage.get("completion_tokens", 0) >= max_tokens else "stop"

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
                        "finish_reason": finish_reason(final_usage),
                    }
                ],
                "usage": final_usage,
            })

        async def _sse_stream():
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, dict[str, Any] | None] | None | BaseException] = asyncio.Queue()

            stopped = threading.Event()

            def _worker() -> None:
                iterator = None
                try:
                    iterator = engine.stream_chat(
                        messages=cleaned_msgs,
                        images=images,
                        image_keys=image_keys,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        enable_thinking=enable_thinking,
                        session_id=session_id,
                    )
                    for item in iterator:
                        if stopped.is_set():
                            return
                        loop.call_soon_threadsafe(queue.put_nowait, item)
                except BaseException as exc:  # pragma: no cover
                    if not stopped.is_set():
                        loop.call_soon_threadsafe(queue.put_nowait, exc)
                finally:
                    if stopped.is_set() and hasattr(iterator, "close"):
                        iterator.close()
                    if not stopped.is_set():
                        loop.call_soon_threadsafe(queue.put_nowait, None)

            threading.Thread(target=_worker, daemon=True).start()
            try:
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
                            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason(usage)}],
                            "usage": usage,
                        }
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                stopped.set()

        return StreamingResponse(_sse_stream(), media_type="text/event-stream")

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/_dedup_health", dedup_health, methods=["GET"]),
            Route("/_dedup_session/{session_id}", release, methods=["DELETE"]),
            Route("/v1/models", list_models, methods=["GET"]),
            Route("/v1/stream/frame", stream_frame, methods=["POST"]),
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        ]
    )
