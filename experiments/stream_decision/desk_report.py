"""Export input and isolation diagnostics without footage, document text or host app names."""

import argparse
import hashlib
import json
from pathlib import Path


def summarize(desk, probe=None):
    raw = desk.read_bytes()
    report = json.loads(raw[raw.index(b"{\n") :])
    if set(report) - {
        "isolation",
        "inside_click",
        "outside_click_refused",
        "hidden_callbacks",
        "hidden_preview_frames",
        "saved_copy_matches",
        "misread_refused",
        "cancelled_worker_released",
        "removed",
        "other_focus_refused",
        "extra_app_revoked",
        "interrupt_drain_s",
        "stale_generation_refused",
        "posted_after_interrupt",
        "inflight_drain_upper_s",
        "inflight_actions",
        "host",
    }:
        raise ValueError("Unreviewed desktop field")
    summary = {"desk_sha256": hashlib.sha256(raw).hexdigest(), "desk": report}
    if probe is None:
        return summary
    grid = probe.read_bytes()
    states = []
    for line in grid.splitlines():
        if not line.startswith(b"{"):
            continue
        row = json.loads(line)
        if "grid" in row:
            states.append({k: row[k] for k in ("grid", "targets", "state", "modal", "unchanged")})
        elif "checks" in row:
            states[-1]["checks"] = row["checks"]
        elif row.get("confirmed_click"):
            states[-1]["click_frame"] = row["frame"]
    if not states or not any(s.get("click_frame") for s in states):
        raise ValueError("Missing click evidence")
    for state in states:
        if (
            set(state["grid"]) != set(state["checks"])
            or sum(state["grid"].values()) != 80
            or any(label.startswith("own / ") != ok for label, ok in state["checks"].items())
            or not state["unchanged"]
        ):
            raise ValueError("Unexpected ownership checks")
    return {
        **summary,
        "probe_sha256": hashlib.sha256(grid).hexdigest(),
        "probe": states,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desk", type=Path)
    parser.add_argument("probe", nargs="?", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.desk, args.probe), indent=2, sort_keys=True))
