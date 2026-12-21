"""Run the real Swift session and a checksum-verified speech sample. No live mic."""

import asyncio
import hashlib
import io
import sys
import time
import urllib.request
import wave

from helljumper.harness.local_voice import RATE, LocalVoice
from helljumper.models.weights import MANIFEST

from skydive_agent.stream_session import log, main, parse_args, pcm_blocks

BLOB = "24a2bfc5c039f9d97db2cf1f2461699b582e0a90"


class SpeechSample:
    def __init__(self):
        model = MANIFEST["sensevoice-int8"]
        url = f"https://huggingface.co/{model['repo']}/resolve/{model['revision']}/test_wavs/zh.wav"
        with urllib.request.urlopen(url, timeout=30) as stream:
            data = stream.read()
        if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != BLOB:
            raise ValueError("Audio source mismatch")
        with wave.open(io.BytesIO(data)) as source:
            if source.getparams()[:3] != (1, 2, RATE):
                raise ValueError("Expected PCM16 mono 16 kHz")
            self.pcm = source.readframes(source.getnframes()) + bytes(RATE * 2)
        self.model = LocalVoice("auto")
        log(
            "sample",
            url=url,
            blob=BLOB,
            models={k: MANIFEST[k] for k in ("silero-vad", "sensevoice-int8")},
        )

    async def listen(self, handle):
        queue = asyncio.Queue(maxsize=32)
        async with asyncio.TaskGroup() as group:
            group.create_task(self.model.listen(pcm_blocks(queue), handle))
            start = time.monotonic()
            for pos in range(0, len(self.pcm), 1280):
                await asyncio.sleep(
                    max(0, start + (pos + 1280) / (2 * RATE) - time.monotonic())
                )
                await queue.put(self.pcm[pos : pos + 1280])


if __name__ == "__main__":
    args = parse_args(
        [
            "--client",
            "app/build/MiniSkydiveStream.app/Contents/MacOS/MiniSkydive",
            "--window",
            sys.argv[1],
            "--once",
            "--plan-only",
            "--record-model-text",
            "--instruction",
            "Find the FAQ category relevant to the next spoken question. Do not click or submit anything.",
        ]
    )
    asyncio.run(main(args, SpeechSample()))
