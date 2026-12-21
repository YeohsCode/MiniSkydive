"""MLX video inference with EfficientStream."""

import time
from collections import deque
from copy import copy
from hashlib import sha256

import mlx.core as mx
import numpy as np
from mlx_vlm.utils import load_model
from PIL import Image
from tokenizers import Tokenizer

from helljumper.platforms.macos.memory import LOAD_BUDGET, require_headroom

from .page_policy import comparison_question, confirmed_change
from .temporal import native_state, pair_frames, positions, resize_grid


def copy_states(cache):
    # ArraysCache.state is a mutable list. Do not alias it across branches.
    return [[mx.array(v) for v in layer.state] for layer in cache]


def restore_states(cache, states):
    for layer, state in zip(cache, states, strict=True):
        layer.state = [mx.array(v) for v in state]


def patches(frames, rows, cols):
    pixels = np.stack(
        [
            np.asarray(
                f.pixels.resize((cols * 32, rows * 32), Image.Resampling.BICUBIC)
            )
            for f in frames
        ]
    )
    # Frame pair, spatial merge tiles, patch indices, RGB, time, then local pixels.
    tiles = pixels.reshape(-1, 2, rows, 2, 16, cols, 2, 16, 3)
    ordered = tiles.transpose(0, 2, 5, 3, 6, 8, 1, 4, 7).reshape(-1, 1536)
    return mx.array(ordered.astype(np.float32) / 127.5 - 1)


class Engine:
    def __init__(
        self,
        name,
        path,
        window_ms,
        *,
        load_budget=LOAD_BUDGET,
        bits=16,
        max_pixels=230400,
        reuse_visual=False,
        refresh_pages=True,
        compact=False,
    ):
        self.streaming = name == "efficientstream-mlx"
        self.refresh_pages = refresh_pages
        self.vision_calls = 0
        self.window_ms = window_ms
        self.max_pixels = max_pixels
        self.reuse_visual = reuse_visual
        self.tok = Tokenizer.from_file(str(path / "tokenizer.json"))
        require_headroom(reserve=load_budget)
        mx.set_cache_limit(32 * 1024**2)
        if bits not in (4, 8, 16):
            raise ValueError("Supported precisions: 4, 8, 16")
        if compact and (not self.streaming or bits != 4):
            raise ValueError("Compact mode requires EfficientStream with --bits 4")
        self.model = load_model(path, lazy=bits != 16)
        require_headroom(reserve=0)
        self.lm = self.model.language_model
        self.bits = bits
        self.embedding_bits = 8 if compact else 16
        if bits != 16:
            from mlx import nn

            if compact:
                embedding = self.lm.model.embed_tokens
                if not self.lm.args.tie_word_embeddings or not isinstance(
                    embedding, nn.Embedding
                ):
                    raise ValueError("Expected a tied, full-precision token embedding")
                self.lm.model.embed_tokens = nn.QuantizedEmbedding.from_embedding(
                    embedding, group_size=64, bits=8
                )
                del embedding
                mx.eval(self.lm.model.embed_tokens.parameters())
                mx.clear_cache()
                require_headroom(reserve=0)
            nn.quantize(
                self.lm,
                bits=bits,
                group_size=64,
                class_predicate=lambda _, layer: isinstance(layer, nn.Linear),
            )
            for layer in self.lm.layers:
                mx.eval(layer.parameters())
            require_headroom(reserve=0)
            mx.eval(self.model.parameters())
            require_headroom(reserve=0)
        self.loaded_bytes = mx.get_active_memory()
        self.pad = "<|video_pad|>" if self.streaming else "<|image_pad|>"
        self.pad_id = self.tok.token_to_id(self.pad)
        self.ends = {
            self.tok.token_to_id(tag) for tag in ("<|im_end|>", "<|endoftext|>")
        }
        self.quiet = {self.tok.token_to_id(tag) for tag in ("</Silence>", "</Standby>")}
        if self.streaming and None in self.quiet:
            raise ValueError("Missing EfficientStream state tokens")
        self.reset()

    def reset(self):
        self.cache = self.lm.make_cache()
        self.kv = [c for c in self.cache if hasattr(c, "keys")]
        self.recurrent = [c for c in self.cache if not hasattr(c, "keys")]
        if len(self.kv) != 6 or len(self.recurrent) != 18:
            raise ValueError("Unexpected Qwen3.5 cache layout")
        self.pos = 0
        self.turns = deque()
        self.last_frame = None
        self.previous_visual = None
        self.last_comparison = None
        self.previous_encoded = None
        self.last_answer = None
        self.system_state = None
        self.system_ids = []
        self.page_index = 0

    def evict(self, start):
        # Only the text anchor is permanent. Every visual turn may expire.
        count = 0
        while self.turns and self.turns[0][0] <= start - self.window_ms:
            _, length = self.turns.popleft()
            prefix = len(self.system_ids)
            for layer in self.kv:
                layer.state = tuple(
                    mx.concatenate(
                        [a[:, :, :prefix], a[:, :, prefix + length :]], axis=2
                    )
                    for a in layer.state
                )
            count += 1
        return count

    def prompt(self, block, labels, chunk, instruction, *, stream_system=None):
        instruction = instruction.replace("<|", "＜|")
        if not self.streaming:
            return (
                (
                    f"<|im_start|>system\n{stream_system}<|im_end|>\n"
                    if stream_system
                    else ""
                )
                + f"<|im_start|>user\n{block}\n{instruction}"
                + ("" if stream_system else "\nDescribe the visible state only.")
                + "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
            )
        visual = "".join(f"<{label:.1f} seconds>{block}" for label in labels)
        visual += f"<{chunk.start_ms / 1000:.1f}-{chunk.end_ms / 1000:.1f} seconds>"
        if self.turns:
            text = "<|im_start|>user\n" + visual
        elif stream_system:
            text = (
                f"<|im_start|>system\n{stream_system}\nUser goal: {instruction}<|im_end|>\n"
                f"<|im_start|>user\n{visual}"
            )
        else:
            text = (
                "<|im_start|>system\nReport visible changes in this stream. Emit </Silence> alone "
                "when nothing is ready. Start observations with </Observe> and summaries with "
                "</Summary>. Give timestamps in seconds. Never predict future frames. "
                "Report visible labels and colors. A button label does not indicate a completed action."
                f"\nObserve this task without acting: {instruction}"
                f"<|im_end|>\n<|im_start|>user\n{visual}"
            )
        return text + "<|im_end|>\n<|im_start|>assistant\n"

    def turn_ids(self, block, labels, chunk, command):
        prompt = self.prompt(
            block, labels, chunk, command.text, stream_system=command.stream_system
        )
        ids = self.tok.encode(prompt, add_special_tokens=False).ids
        if self.streaming and not self.turns:
            if self.system_state is None:
                # Save only the system turn, never its first screenshot.
                end = next(i for i, token in enumerate(ids) if token in self.ends) + 1
                self.system_ids = ids[:end]
                self.forward(self.system_ids, [list(range(end))] * 3)
                self.system_state = copy_states(self.cache)
                self.pos = end
            if ids[: len(self.system_ids)] != self.system_ids:
                raise ValueError("System instruction changed without a stream reset")
            ids = ids[len(self.system_ids) :]
        return ids

    def forward(self, ids, coords, features=None, *, cache=None, blocked=()):
        tokens = mx.array([ids])
        embeds = self.lm.model.embed_tokens(tokens)
        if features is not None:
            indices = [i for i, t in enumerate(ids) if t == self.pad_id]
            if len(indices) != features.shape[0]:
                raise ValueError("Visual projection count mismatch")
            embeds[0, mx.array(indices)] = features.astype(embeds.dtype)
        out = self.lm(
            tokens,
            inputs_embeds=embeds,
            cache=self.cache if cache is None else cache,
            position_ids=mx.array(coords)[:, None, :],
            logits_to_keep=1,
        )
        logits = out.logits[0, -1]
        if blocked:
            logits[mx.array(blocked)] = -float("inf")
        answer = mx.argmax(logits)
        mx.eval(answer)
        return answer.item()

    def encode_frames(self, frames, rows, cols):
        self.vision_calls += 1
        tower = self.model.vision_tower
        data = patches(frames, rows, cols).astype(tower.patch_embed.proj.weight.dtype)
        feats, _ = tower(data, mx.array([[len(frames) // 2, rows * 2, cols * 2]]))
        return feats

    def stream_question(self, question, limit=96, stop=None):
        """Branch from the live stream. No screenshot or new visual encoding."""
        if not self.streaming or not self.turns:
            raise ValueError("An active video stream is required")
        require_headroom(reserve=0)
        cache = self.lm.make_cache()
        restore_states(cache, (layer.state for layer in self.cache))
        prompt = (
            "<|im_start|>user\n"
            + question.replace("<|", "＜|")
            + "<|im_end|>\n<|im_start|>assistant\n"
        )
        ids = self.tok.encode(prompt, add_special_tokens=False).ids
        coords, pos = positions(ids, self.pad_id, 0, 0, 0, self.pos)
        return self._answer(cache, ids, coords, pos, None, limit, stop=stop)

    def _answer(self, cache, ids, coords, pos, features, limit, stop=None):
        tags = ("</Silence>", "</Standby>", "</Observe>", "</Summary>", "<think>")
        blocked = [t for tag in tags if (t := self.tok.token_to_id(tag)) is not None]
        token = self.forward(ids, coords, features, cache=cache, blocked=blocked)
        generated = []
        while token not in self.ends and len(generated) < limit:
            if stop is not None and stop.is_set():
                raise InterruptedError("Inference cancelled")
            if len(generated) % 8 == 0:
                require_headroom(reserve=0)
            generated.append(token)
            token = self.forward([token], [[pos]] * 3, cache=cache)
            pos += 1
        require_headroom(reserve=0)
        self.last_answer = {
            "token_ids": generated,
            "finish_reason": "eos" if token in self.ends else "length",
        }
        answer = self.tok.decode(generated, skip_special_tokens=False).strip()
        return answer.removeprefix("</Response>").strip()

    def decode_turn(self, token, stop):
        generated = []
        tail = []
        while token not in self.ends and not stop.is_set():
            if len(generated) % 8 == 0:
                require_headroom(reserve=0)
            generated.append(token)
            if token in self.quiet or len(generated) >= 64:
                tail.append(token)
                break
            token = self.forward([token], [[self.pos]] * 3)
            self.pos += 1
        if stop.is_set():
            raise InterruptedError("Inference cancelled")
        if self.streaming:
            tail += self.tok.encode("<|im_end|>\n", add_special_tokens=False).ids
            self.forward(tail, [list(range(self.pos, self.pos + len(tail)))] * 3)
            self.pos += len(tail)
        return generated

    def update(self, chunk, command, stop):
        if (
            not self.streaming
            or not self.refresh_pages
            or self.last_frame is None
            or self.last_frame.pixels.tobytes() == chunk.frames[-1].pixels.tobytes()
        ):
            return self._update_candidate(chunk, command, stop)
        # Compare on an isolated candidate. The committed page stays intact until
        # comparison and (when confirmed) both kinds of state refresh finish.
        candidate = copy(self)
        candidate.cache = self.lm.make_cache()
        restore_states(candidate.cache, (layer.state for layer in self.cache))
        candidate.kv = [c for c in candidate.cache if hasattr(c, "keys")]
        candidate.recurrent = [c for c in candidate.cache if not hasattr(c, "keys")]
        candidate.turns = deque(self.turns)
        try:
            result = candidate._update_candidate(chunk, command, stop)
        except BaseException:
            self.last_comparison = candidate.last_comparison
            raise
        self.__dict__.update(candidate.__dict__)
        return result

    def compare_encoded(self, encoded, question, stop):
        """Compare exactly two encoded chunks, without old captions or vision calls."""
        branch = copy(self)
        branch.cache = self.lm.make_cache()
        restore_states(branch.cache, self.system_state)
        branch.pos = len(self.system_ids)
        branch.turns = deque()
        end = self.tok.encode("<|im_end|>\n", add_special_tokens=False).ids
        for ids, features, rows, cols, blocks in (self.previous_encoded, encoded):
            if stop.is_set():
                raise InterruptedError("Inference cancelled")
            coords, branch.pos = positions(
                ids, self.pad_id, rows, cols, blocks, branch.pos
            )
            branch.forward(ids, coords, features)
            branch.forward(end, [list(range(branch.pos, branch.pos + len(end)))] * 3)
            branch.pos += len(end)
            branch.turns.append((0, len(ids) + len(end)))
        text = branch.stream_question(question, limit=48, stop=stop)
        self.last_comparison = {
            "question": question,
            "answer": text,
            "scope": "text_anchor_previous_and_incoming_features",
            "additional_vision_calls": branch.vision_calls - self.vision_calls,
            **branch.last_answer,
        }
        return confirmed_change(text)

    def _update_candidate(self, chunk, command, stop):
        require_headroom(reserve=0)
        self.last_comparison = None
        tic = time.monotonic_ns()
        if not self.streaming:
            self.reset()
        actual = chunk.frames if self.streaming else chunk.frames[-1:]
        previous = self.last_frame
        carried = bool(self.turns)
        frames, labels = pair_frames(actual)
        rows, cols = resize_grid(*frames[0].pixels.size, self.max_pixels)
        block = "<|vision_start|>" + self.pad * (rows * cols) + "<|vision_end|>"
        ids = self.turn_ids(block, labels, chunk, command)
        # Only the vision tower is independent of absolute time. Every input
        # still advances the LM with fresh temporal labels and rotary positions.
        encode_ns = time.monotonic_ns()
        reused = False
        if self.streaming and self.reuse_visual:
            key = tuple(
                (f.pixels.size, f.pixels.mode, sha256(f.pixels.tobytes()).digest())
                for f in frames
            )
            if self.previous_visual is not None and self.previous_visual[0] == key:
                feats = self.previous_visual[1]
                reused = True
            else:
                feats = self.encode_frames(frames, rows, cols)
                self.previous_visual = (key, feats)
        else:
            feats = self.encode_frames(frames, rows, cols)
        # MLX is lazy: finish vision work before timing comparison so pending
        # image encoding is not falsely attributed to the comparison decoder.
        mx.eval(feats)
        encode_ms = (time.monotonic_ns() - encode_ns) / 1e6
        encoded = (ids, feats, rows, cols, len(labels))
        comparison_ns = time.monotonic_ns()
        refreshed = False
        if (
            self.streaming
            and self.refresh_pages
            and previous is not None
            and previous.pixels.tobytes() != actual[-1].pixels.tobytes()
        ):
            question = comparison_question(
                previous.pts_ms, actual[-1].pts_ms, command.change_question
            )
            refreshed = self.compare_encoded(encoded, question, stop)
        comparison_ms = (time.monotonic_ns() - comparison_ns) / 1e6
        commit_ns = time.monotonic_ns()
        if refreshed:
            restore_states(self.cache, self.system_state)
            self.turns.clear()
            self.page_index += 1
            self.pos = len(self.system_ids)
        evicted = self.evict(chunk.start_ms)
        before = self.kv[0].offset
        coords, self.pos = positions(
            ids, self.pad_id, rows, cols, len(labels), self.pos
        )
        token = self.forward(ids, coords, feats)
        first = (time.monotonic_ns() - tic) / 1e6
        generated = self.decode_turn(token, stop)
        self.turns.append((chunk.end_ms, self.kv[0].offset - before))
        self.previous_encoded = encoded
        mx.eval([layer.state for layer in self.cache])
        require_headroom(reserve=0)
        length = self.kv[0].offset
        if any(c.offset != length for c in self.kv) or any(
            c[0] is None or c[1] is None for c in self.recurrent
        ):
            raise RuntimeError("Missing recurrent state or inconsistent KV")
        anchor = len(self.system_ids) if self.streaming else 0
        if anchor + sum(n for _, n in self.turns) != length:
            raise RuntimeError("KV length differs from recorded turns")
        if self.streaming:
            self.last_frame = actual[-1]
        raw = self.tok.decode(generated, skip_special_tokens=False).strip()
        state = (
            native_state(raw) if self.streaming else "Response" if raw else "unknown"
        )
        return (
            state,
            raw,
            {
                "encoded_frames": 0 if reused else len(actual),
                "reused_frames": len(actual) if reused else 0,
                "padding": len(frames) - len(actual),
                "visual_tokens": feats.shape[0],
                "encoded_size": [cols * 32, rows * 32],
                "pair_seconds": labels,
                "first_token_ms": round(first, 3),
                "encode_ms": round(encode_ms, 3),
                "generated_tokens": len(generated),
                "generated_token_scope": "committed_observation",
                "cache_hits": int(carried),
                "page_refresh": refreshed,
                "comparison_performed": self.last_comparison is not None,
                "comparison_ms": round(comparison_ms, 3),
                "comparison_tokens": len(self.last_comparison["token_ids"])
                if self.last_comparison
                else 0,
                "commit_ms": round((time.monotonic_ns() - commit_ns) / 1e6, 3),
                "comparison_confirmed_change": refreshed,
                "cache_policy": "text_anchor_pair_compare_commit_v3",
                "anchor_tokens": len(self.system_ids),
                "page_index": self.page_index,
                "evictions": evicted,
                "kv_tokens": length,
                "recurrent_layers": len(self.recurrent),
                "position": self.pos,
                "retrieval": False,
                "metal_peak_bytes": mx.get_peak_memory(),
                "metal_active_bytes": mx.get_active_memory(),
                "metal_loaded_bytes": self.loaded_bytes,
                "embedding_bits": self.embedding_bits,
            },
        )
