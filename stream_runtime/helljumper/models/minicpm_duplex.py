"""OpenBMB MiniCPMO duplex, video and optional audio in / text out, from the verified MLX release."""

import importlib
import json
import sys
import tempfile
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from helljumper.platforms.macos.memory import GIB, require_headroom, snapshot

from .weights import MINICPM, verify


def _official(path):
    # Only import verified release files, never arbitrary code or cached bytecode
    # beside the checkpoint. The pinned release unconditionally loads a vocoder
    # even with generate_audio=False. Guard only that call in a private copy.
    package = "_helljumper_openbmb_2f69d71"
    with tempfile.TemporaryDirectory() as temp:
        dest = Path(temp) / package
        dest.mkdir()
        (dest / "__init__.py").touch()
        for name in (
            "configuration_minicpmo",
            "modeling_minicpmo",
            "modeling_navit_siglip",
            "processing_minicpmo",
            "tokenization_minicpmo_fast",
            "utils",
        ):
            file = name + ".py"
            code = (path / file).read_text()
            if name == "modeling_minicpmo":
                call = "        instance.model.init_tts(enable_float16=enable_float16, n_timesteps=n_timesteps)"
                if code.count(call) != 1:
                    raise RuntimeError("Unexpected OpenBMB duplex initializer")
                code = code.replace(
                    call, "        if instance.generate_audio:\n    " + call
                )
            (dest / file).write_text(code)
        sys.path.insert(0, temp)
        try:
            return tuple(
                importlib.import_module(package + "." + m)
                for m in (
                    "modeling_minicpmo",
                    "processing_minicpmo",
                    "tokenization_minicpmo_fast",
                )
            )
        finally:
            sys.path.remove(temp)


def _state(path, model, audio):
    import mlx.core as mx
    import numpy as np
    import torch

    from .minicpm_int4 import PackedLinear, repack

    index = json.loads((path / "model.safetensors.index.json").read_bytes())[
        "weight_map"
    ]
    weights = {}
    for file in sorted(set(index.values())):
        for key, x in mx.load(str(path / file)).items():
            if index[key] != file:
                raise RuntimeError("Weight index mismatch")
            if key.startswith(("language_model.", "vision_tower.", "resampler.")) or (
                audio and key.startswith(("audio_encoder.", "audio_projection_layer."))
            ):
                weights[key] = x
    state = {}
    for key in sorted(weights):
        if key.endswith((".scales", ".biases")):
            continue
        value = weights.pop(key)
        if key.startswith("language_model.model.layers.") and value.dtype == mx.uint32:
            name = key.replace("language_model.", "llm.").removesuffix(".weight")
            layer = PackedLinear(model.get_submodule(name))
            model.set_submodule(name, layer)
            prefix = key.removesuffix("weight")
            state[name + ".weight"], state[name + ".params"] = repack(
                value, weights.pop(prefix + "scales"), weights.pop(prefix + "biases")
            )
            continue
        if value.dtype == mx.uint32:
            prefix = key.removesuffix("weight")
            value = mx.dequantize(
                value,
                weights.pop(prefix + "scales"),
                weights.pop(prefix + "biases"),
                group_size=64,
                bits=4,
                mode="affine",
            )
        if value.dtype != mx.bfloat16:
            raise RuntimeError(f"Unexpected tensor type for {key}: {value.dtype}")
        tensor = torch.from_numpy(np.array(value.view(mx.uint16), copy=True)).view(
            torch.bfloat16
        )
        name = (
            key.replace("language_model.", "llm.")
            .replace("vision_tower.", "vpm.")
            .replace("audio_encoder.", "apm.")
            .replace("encoder_layers.", "encoder.layers.")
        )
        if name == "vpm.embeddings.patch_embedding.weight":
            tensor = tensor.permute(0, 3, 1, 2).contiguous()
        if name in ("apm.conv1.weight", "apm.conv2.weight"):
            tensor = tensor.transpose(1, 2).contiguous()
        state[name] = tensor.to("mps")
        if tensor.nbytes >= 128 * 1024**2:
            torch.mps.synchronize()
    if weights:
        raise RuntimeError("Unused quantization parameters")
    for suffix in ("weight", "bias"):
        state["resampler.attn.in_proj_" + suffix] = torch.cat(
            [state.pop(f"resampler.attn.{k}_proj.{suffix}") for k in "qkv"]
        )
    return state


def _wait_for_memory(reserve=0):
    import torch

    # Shader compilation and initial prefill can temporarily raise pressure.
    if not snapshot().allows(reserve):
        torch.mps.empty_cache()
        deadline = time.monotonic() + 15
        while not snapshot().allows(reserve) and time.monotonic() < deadline:
            time.sleep(1)
    require_headroom(reserve=reserve)


def load_duplex(*, audio=False):
    path = verify(MINICPM)
    import torch
    from accelerate import init_empty_weights

    if not torch.backends.mps.is_available():
        raise RuntimeError("OpenBMB duplex requires PyTorch MPS on this Mac")
    _wait_for_memory(reserve=16 * GIB)
    source, processing, tokenization = _official(path)
    cls = source.MiniCPMO
    config = cls.config_class.from_pretrained(str(path), local_files_only=True)
    config._name_or_path = str(path)
    config.init_audio = audio
    config.init_tts = False
    config._attn_implementation = "eager"
    if config.quantization != {"bits": 4, "group_size": 64, "mode": "affine"}:
        raise ValueError("Unexpected MiniCPM MLX quantization")
    with init_empty_weights():
        model = cls(config)
    model.processor = processing.MiniCPMOProcessor(
        image_processor=processing.MiniCPMVImageProcessor.from_pretrained(
            str(path), local_files_only=True
        ),
        audio_processor=processing.MiniCPMAAudioProcessor.from_pretrained(
            str(path), local_files_only=True
        ),
        tokenizer=tokenization.MiniCPMOTokenizerFast.from_pretrained(
            str(path), local_files_only=True
        ),
    )
    import mlx.core as mx

    previous = mx.set_cache_limit(64 * 1024**2)
    try:
        model.load_state_dict(_state(path, model, audio), strict=True, assign=True)
    finally:
        mx.clear_cache()
        mx.set_cache_limit(previous)
    torch.mps.synchronize()
    torch.mps.empty_cache()
    model.eval().to("mps")
    return model.as_duplex(
        device="mps", generate_audio=False, sliding_window_mode="basic"
    )


class DuplexSession:
    """A single ordered OpenBMB session. No screen judging or action dispatch."""

    def __init__(self, instruction, *, audio=False):
        try:
            compatible = (
                version("transformers") == "4.51.0" and version("torch") == "2.8.0"
            )
        except PackageNotFoundError:
            compatible = False
        if not compatible:
            raise RuntimeError(
                "Use the isolated environment from requirements-duplex.txt"
            )
        import torch

        self.closed = False
        self.audio = audio
        self.commit = 0
        self.pending = []
        self.discard_turn = False
        self.last = None
        with torch.inference_mode():
            self.stream = load_duplex(audio=audio)
            self.mps_bytes = torch.mps.current_allocated_memory()
            self.tensors = len(self.stream.model.state_dict())
            _wait_for_memory()
            self.stream.prepare(prefix_system_prompt=instruction)
            torch.mps.synchronize()
            torch.mps.empty_cache()
        self.anchor_tokens = self.stream.decoder.get_cache_length()
        if self.anchor_tokens <= 0:
            raise RuntimeError("No duplex system prompt in the cache")

    def close(self):
        self.closed = True
        self.stream.set_session_stop()

    def advance(self, frames=(), *, audio=None, question=None, trace_unmarked=False):
        """Append either a visual unit (optionally with audio) or a text follow-up."""
        import torch

        if self.closed:
            raise RuntimeError("Duplex session ended")
        if question is not None:
            if frames or audio is not None or not question.strip() or self.last is None:
                raise ValueError("A text follow-up needs a previous video unit")
            inputs = {"text_list": [question]}
        else:
            if not frames or self.audio != (audio is not None):
                raise ValueError("Missing frames or incompatible audio mode")
            inputs = {
                "frame_list": [f.pixels.convert("RGB") for f in frames],
                "audio_waveform": audio,
                "max_slice_nums": 1,
                "batch_vision_feed": True,
            }
        start = time.monotonic()
        _wait_for_memory()
        guard_ms = (time.monotonic() - start) * 1000
        # A failed partial prefill must never be reused as a committed unit.
        try:
            with torch.inference_mode():
                event = self._step(inputs, frames, trace_unmarked)
                event["memory_check_ms"] = round(guard_ms, 2)
                return event
        except BaseException:
            self.close()
            raise

    def _step(self, inputs, frames, trace_unmarked):
        import torch

        stream = self.stream
        started = time.monotonic()
        before = stream.decoder.get_cache_length()
        result = stream.streaming_prefill(**inputs)
        torch.mps.synchronize()
        if not result["success"] or stream.pending_logits is None:
            raise RuntimeError(f"Duplex prefill unavailable: {result['reason']}")
        if not torch.isfinite(stream.pending_logits).all().item():
            raise RuntimeError("Non-finite duplex logits")
        schema = stream.prefill_schema_tokens[-1]
        images = sum(isinstance(x, tuple) and x[0] == "img" for x in schema)
        audio = sum(isinstance(x, tuple) and x[0] == "audio" for x in schema)
        if images != len(frames) or audio != int(
            inputs.get("audio_waveform") is not None
        ):
            raise RuntimeError("Duplex prefill input count mismatch")
        prefilled = stream.decoder.get_cache_length()
        if prefilled <= before:
            raise RuntimeError("Duplex prefill did not advance the cache")
        ready = time.monotonic()
        first = len(stream.total_ids)
        output = stream.streaming_generate(decode_mode="greedy")
        torch.mps.synchronize()
        elapsed = time.monotonic() - ready
        cache = stream.decoder.get_cache_length()
        if self.closed or stream.is_session_stop_set() or stream.is_break_set():
            raise InterruptedError("Duplex session interrupted")
        listen, text, end = output["is_listen"], output["text"], output["end_of_turn"]
        ids = stream.total_ids[first:]
        # The upstream text path can emit ordinary tokens in the marker slot.
        # Only the experiment can log these closed units as unavailable. Never
        # restore the omitted token into the official response or a later turn.
        unmarked = (
            trace_unmarked
            and (stream.current_mode == "TEXT" or self.discard_turn)
            and listen is False
            and len(ids) >= 2
            and ids[0] not in (stream.listen_token_id, stream.speak_token_id)
            and ids[-2:]
            == [
                stream.chunk_eos_token_id,
                stream.tokenizer.convert_tokens_to_ids("</unit>"),
            ]
        )
        if (
            type(listen) is not bool
            or type(end) is not bool
            or not isinstance(text, str)
            or (listen and (text or end))
            or len(stream.total_ids) <= first
            or (
                not unmarked
                and ids[0]
                != (stream.listen_token_id if listen else stream.speak_token_id)
            )
            or cache <= self.anchor_tokens
        ):
            raise RuntimeError(
                f"Incomplete duplex output ({stream.current_mode}, "
                f"listen={listen!r}, end={end!r}, length={len(text) if isinstance(text, str) else None}, "
                f"ids={stream.total_ids[first : first + 4]}, "
                f"expected={stream.listen_token_id if listen else stream.speak_token_id})"
            )
        if frames:
            self.last = frames[-1]
            self.commit += 1
        discard = self.discard_turn or unmarked
        self.discard_turn = discard and not end and not listen
        if discard:
            self.pending.clear()
        if text and not discard:
            self.pending.append(text)
        response = None
        if end:
            response = "".join(self.pending).strip() or None
            self.pending.clear()
        return {
            "event": "duplex_unit",
            "mode": stream.current_mode,
            "frame": self.last.frame,
            "pts_ms": self.last.pts_ms,
            "window": self.last.window,
            "commit": self.commit,
            "generation": 1,
            "frames": [f.frame for f in frames],
            "frame_times_ms": [f.pts_ms for f in frames],
            "audio_embeddings": audio,
            "vision_embeddings": images,
            "is_listen": listen,
            "text": text,
            "end_of_turn": end,
            "response": response,
            "generated_ids": ids,
            "discarded_turn": discard,
            "unmarked_text": stream.tokenizer.decode(ids[:-2], skip_special_tokens=True)
            if unmarked
            else None,
            "kv_before": before,
            "kv_prefilled": prefilled,
            "kv_after": cache,
            "prefill_ms": round((ready - started) * 1000, 2),
            "generate_ms": round(elapsed * 1000, 2),
        }
