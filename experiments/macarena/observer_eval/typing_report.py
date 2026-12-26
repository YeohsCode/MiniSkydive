"""Summarize completed inputs and retain the early stop, without OCR or clipboard data."""
import hashlib
import json
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2] / "runs/observer26"


def report(name):
    raw = (ROOT / name / "events.jsonl").read_bytes()
    plan, *rows = map(json.loads, raw.splitlines())
    cases = plan["cases"]
    order = [(i, mode) for i in range(6) for mode in
             (("legacy", "direct") if i % 2 == 0 else ("direct", "legacy"))]
    if plan["event"] != "plan" or len(cases) != 6 or len({s["kind"] for s in cases}) != 6:
        raise ValueError("Unexpected sample")
    expected = order[:1] if name == "typeRepeat" else order
    if [(e["index"], e["mode"]) for e in rows] != expected:
        raise ValueError("Partial run or order mismatch")
    cleaned = []
    for row in rows:
        if cleaned and row["frame"] <= cleaned[-1]["frame"]:
            raise ValueError("Repeated view")
        if not {"public.rtf", "public.utf8-plain-text"} <= set(row["before_types"]):
            raise ValueError("Unconfirmed initial clipboard")
        columns = ("index", "frame", "mode", "entered", "input_nfc", "saved", "saved_nfc",
                   "preserved", "unchanged", "visible", "duration_ms")
        cleaned.append(dict(kind=cases[row["index"]]["kind"], **{k: row.get(k) for k in columns}))
    timings = {
        mode: round(median(r["duration_ms"] for r in rows if r["mode"] == mode), 3)
        for mode in {r["mode"] for r in rows}
    }
    return dict(series=name, sha256=hashlib.sha256(raw).hexdigest(), source=plan["source"],
                direct=plan["candidate"], script=plan["script"], median_ms=timings,
                stopped=name == "typeRepeat", samples=cleaned)


if __name__ == "__main__":
    for series in ("typePilot", "typeGrapheme", "typeRepeat", "typeFront"):
        print(json.dumps(report(series), sort_keys=True, separators=(",", ":")))
