"""Validate a complete 16 kHz mono PCM16 recording sent on button release."""

import base64
from typing import Any

MAX_PCM_BYTES = 16_000 * 2 * 20


def released_audio(data: dict[str, Any]) -> bytes:
    encoded = data.get("samples")
    if data.get("sample_rate") != 16_000 or not isinstance(encoded, str):
        raise ValueError("Expected 16 kHz mono PCM16")
    if len(encoded) > ((MAX_PCM_BYTES + 2) // 3) * 4:
        raise ValueError("Recording exceeds 20 seconds")
    samples = base64.b64decode(encoded, validate=True)
    if len(samples) % 2 or len(samples) > MAX_PCM_BYTES:
        raise ValueError("Invalid recording length")
    return samples if any(samples) else b""
