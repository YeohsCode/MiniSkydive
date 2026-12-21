"""Geometry shared by the model adapter and CPU-only tests."""

import math
import re


def resize_grid(width, height, max_pixels=230400):
    if min(width, height) <= 0 or max(width, height) / min(width, height) > 200:
        raise ValueError("Unsupported aspect ratio")
    rows, cols = max(1, round(height / 32)), max(1, round(width / 32))
    if rows * cols * 1024 > max_pixels:
        ratio = math.sqrt(max_pixels / (width * height))
        rows, cols = max(1, int(height * ratio / 32)), max(1, int(width * ratio / 32))
    elif rows * cols * 1024 < 3136:
        ratio = math.sqrt(3136 / (width * height))
        rows, cols = math.ceil(height * ratio / 32), math.ceil(width * ratio / 32)
    return rows, cols


def pair_frames(frames):
    frames = list(frames)
    if len(frames) % 2:
        frames.append(frames[-1])
    return frames, [
        (a.pts_ms + b.pts_ms) / 2000 for a, b in zip(frames[::2], frames[1::2])
    ]


def positions(tokens, pad, rows, cols, blocks, start):
    coords = []
    runs = 0
    index = 0
    while index < len(tokens):
        if tokens[index] != pad:
            coords.append((start, start, start))
            start += 1
            index += 1
            continue
        if tokens[index : index + rows * cols] != [pad] * (rows * cols):
            raise ValueError("Broken visual token block")
        coords.extend(
            (start, start + y, start + x) for y in range(rows) for x in range(cols)
        )
        runs += 1
        start += max(rows, cols)
        index += rows * cols
    if runs != blocks:
        raise ValueError("Wrong number of visual blocks")
    return list(zip(*coords)), start


def native_state(raw):
    tag = re.match(r"^</(Silence|Standby|Observe|Summary|Response)>", raw)
    return tag[1] if tag else "unknown"
