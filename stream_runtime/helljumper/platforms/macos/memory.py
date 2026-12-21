"""Monitor physical headroom and macOS memory pressure separately."""

import re
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache

GIB = 1 << 30
LOAD_BUDGET = 4 * GIB
SAFETY_MARGIN = GIB


@lru_cache(maxsize=1)
def physical_bytes():
    return int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"]))


@dataclass(frozen=True)
class Memory:
    unused: int
    file_backed: int
    inactive_file_floor: int
    pressure: int
    available: int | None = None

    @property
    def headroom(self):
        # Credit only the conservative lower bound on inactive file cache.
        measured = (
            self.available
            if self.available is not None
            else self.unused + self.inactive_file_floor
        )
        return measured - SAFETY_MARGIN

    def allows(self, reserve=0, *, total_bytes=None):
        if total_bytes is None:
            total_bytes = physical_bytes()
        return (
            self.pressure == 1 and self.headroom >= (total_bytes + 19) // 20 + reserve
        )


def snapshot():
    if sys.platform != "darwin":
        raise RuntimeError("Local MLX inference requires macOS")
    stats = subprocess.check_output(["/usr/bin/vm_stat"], text=True)
    page = re.search(r"page size of (\d+) bytes", stats)
    counts = dict(re.findall(r"^([\w -]+):\s+(\d+)", stats, re.MULTILINE))
    if page is None:
        raise RuntimeError("Cannot measure unified memory. Model loading blocked.")

    def size(name):
        if name not in counts:
            raise RuntimeError(f"Missing vm_stat counter: {name}")
        return int(page[1]) * int(counts[name])

    speculative = size("Pages speculative")
    backed = size("File-backed pages")
    # Lower bound only. Exclude speculative pages to avoid double counting.
    inactive_files = max(
        0, min(backed - speculative, size("Pages inactive") - size("Anonymous pages"))
    )
    pressure = int(
        subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]
        )
    )
    # Free pages alone exclude memory macOS can reclaim. Use the operating
    # system's availability estimate while retaining the independent pressure
    # gate and the same safety margin, reserve and five-percent floor.
    query = subprocess.check_output(["/usr/bin/memory_pressure", "-Q"], text=True)
    match = re.search(r"System-wide memory free percentage:\s*(\d+)%", query)
    if match is None or not 0 <= int(match[1]) <= 100:
        raise RuntimeError("Cannot measure macOS memory availability")
    available = physical_bytes() * int(match[1]) // 100
    return Memory(
        size("Pages free") + speculative, backed, inactive_files, pressure, available
    )


def unused_bytes():
    return snapshot().unused


def require_headroom(reserve=LOAD_BUDGET):
    memory = snapshot()
    if not memory.allows(reserve):
        raise RuntimeError(
            f"Memory guard: {memory.unused / GIB:.2f} GiB unused, "
            f"{memory.available / GIB:.2f} GiB system-estimated available, "
            f"pressure level {memory.pressure}, reserve {reserve / GIB:.2f} GiB. "
            "Inference blocked to stay below the 95% ceiling."
        )
