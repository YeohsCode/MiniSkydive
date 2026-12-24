"""Evidence for a browser-to-editor image transfer in a pinned desktop trial."""
from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image


@dataclass
class ImageTransfer:
    clipboard_version: int
    started_ns: int = field(default_factory=time.time_ns)
    filename: str | None = None

    def note_name(self, text: str) -> None:
        name = Path(text)
        if (
            name.name == text and not text.startswith(".") and "\x00" not in text
            and name.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff"}
        ):
            self.filename = text

    def confirmed_file(self, folders: tuple[Path, ...]) -> Path | None:
        if not self.filename:
            return None
        matches = []
        for folder in folders:
            path = folder / self.filename
            try:
                metadata = path.lstat()
                created = getattr(metadata, "st_birthtime_ns", None)
                if created is None:
                    created = int(getattr(metadata, "st_birthtime", 0) * 1_000_000_000) or metadata.st_ctime_ns
                if not stat.S_ISREG(metadata.st_mode) or created < self.started_ns or metadata.st_size == 0:
                    continue
                with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as stream:
                    if not os.path.samestat(metadata, os.fstat(stream.fileno())):
                        continue
                    with Image.open(stream, formats=("JPEG", "PNG", "WEBP", "GIF", "TIFF")) as image:
                        image.verify()
                    stream.seek(0)
                    with Image.open(stream) as image:
                        image.load()
                current = path.lstat()
                if os.path.samestat(metadata, current) and metadata.st_mtime_ns == current.st_mtime_ns:
                    matches.append(path)
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                continue
        return matches[0] if len(matches) == 1 else None
