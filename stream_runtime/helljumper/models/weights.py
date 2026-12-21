import hashlib
import json
import os
from pathlib import Path

MINICPM = "minicpm-o-4_5-mlx-4bit"
DEFAULT_OBSERVER = "efficientstream-mlx"
MANIFEST = json.loads(Path(__file__).with_name("manifest.json").read_text())
BACKENDS = tuple(name for name, spec in MANIFEST.items() if not spec.get("fetch_only"))


def directory(name):
    return Path(os.getenv("HELLJUMPER_MODELS", ".local/models")) / name


def valid(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    h = (
        hashlib.sha256()
        if len(digest) == 64
        else hashlib.sha1(f"blob {size}\0".encode())
    )
    with path.open("rb") as f:
        for data in iter(lambda: f.read(2**20), b""):
            h.update(data)
    return h.hexdigest() == digest


def verify(name):
    root = directory(name)
    for file, spec in MANIFEST[name]["files"].items():
        if not valid(root / file, *spec):
            raise ValueError(
                f"{name}: missing or invalid {root / file}. Run python -m helljumper.models.fetch {name}"
            )
    return root.resolve()
