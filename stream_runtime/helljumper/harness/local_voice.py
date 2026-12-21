"""Opt-in local voice input. Only a completed utterance may start a task."""

import asyncio

from ..models.weights import verify

RATE = 16000
BLOCK = 512
MAX_SECONDS = 20


class LocalVoice:
    def __init__(self, language):
        import sherpa_onnx as sherpa

        cfg = sherpa.VadModelConfig()
        cfg.silero_vad.model = str(verify("silero-vad") / "silero_vad.onnx")
        cfg.silero_vad.window_size = BLOCK
        cfg.silero_vad.min_speech_duration = 0.096
        cfg.silero_vad.min_silence_duration = 0.55
        cfg.silero_vad.max_speech_duration = MAX_SECONDS + 2
        self.vad = sherpa.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)
        root = verify("sensevoice-int8")
        self.recognizer = sherpa.OfflineRecognizer.from_sense_voice(
            model=str(root / "model.int8.onnx"),
            tokens=str(root / "tokens.txt"),
            num_threads=2,
            language=language,
            use_itn=True,
            provider="cpu",
        )

    def decode(self, samples):
        stream = self.recognizer.create_stream()
        stream.accept_waveform(RATE, samples)
        self.recognizer.decode_stream(stream)
        return stream.result.text.strip()

    async def listen(self, blocks, handle):
        import numpy as np

        # One CPU decoder. Keep the newest pending hypothesis only. A new
        # onset supersedes even a final that is still being decoded.
        jobs = asyncio.Queue(maxsize=1)
        epoch = 0

        def submit(kind, samples):
            if jobs.full():
                jobs.get_nowait()
                jobs.task_done()
            jobs.put_nowait((epoch, kind, samples))

        async def decode_loop():
            while True:
                version, kind, samples = await jobs.get()
                try:
                    if version != epoch:
                        continue
                    text = await asyncio.to_thread(self.decode, samples)
                    if version == epoch and not (kind == "partial" and jobs.full()):
                        await handle(kind, text)
                finally:
                    jobs.task_done()

        active = False
        async with asyncio.TaskGroup() as group:
            worker = group.create_task(decode_loop())
            async for block in blocks:
                if len(block) != BLOCK * 2:
                    raise ValueError("Expected 512 mono PCM16 samples")
                self.vad.accept_waveform(
                    np.frombuffer(block, "<i2").astype(np.float32) / 32768
                )
                if self.vad.is_speech_detected():
                    if not active:
                        epoch += 1
                        active = True
                        count = 0
                        await handle("interrupt", "")
                    count += 1
                    if count * BLOCK >= MAX_SECONDS * RATE:
                        raise ValueError(
                            "Utterance too long, refusing a truncated command"
                        )
                    if count % 12 == 0:
                        submit("partial", self.vad.current_segment.samples)
                while not self.vad.empty():
                    if active:
                        submit("final", self.vad.front.samples)
                        active = False
                    self.vad.pop()
            # A disconnected source must not turn an unfinished phrase into a command.
            await jobs.join()
            worker.cancel()
