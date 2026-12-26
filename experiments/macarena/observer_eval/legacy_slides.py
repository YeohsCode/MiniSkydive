"""Reconcile existing, privately held presentation artifacts with the legacy runs.

Read existing packages only. Report typed-vs-stored disagreement and direct media
references, never the unexpected text or a claim of visual success. Layout and
master artwork must still be checked in a renderer.
"""

import argparse
import csv
import hashlib
import json
import re
import statistics
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
RUNS = HERE.parents[2] / "runs"
MANIFEST = HERE / "results/legacy-ppt.csv"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plain(text):
    return re.sub(r"\s", "", text).casefold()


def package(path, actions):
    """Check stored text against the original input requests, excluding short placeholders."""
    typed = [
        (e["ts"], plain(r["args"]["text"]))
        for e in actions for r in e["results"]
        if r["verb"] == "type" and r["ok"] and not r.get("simulated")
    ]
    with ZipFile(path) as z:
        slides = sorted(n for n in z.namelist() if re.fullmatch("ppt/slides/slide[0-9]+.xml", n))
        if sum(i.file_size for i in z.infolist()) > 64 * 1024 * 1024 or len(slides) != 3:
            raise ValueError("Expected a small three-page match")
        counts, pictures, missing, times = [], [], [], []
        for number, n in enumerate(slides, 1):
            slide = ET.fromstring(z.read(n))
            pictures.append(len(slide.findall(".//{*}pic")))
            matched = []
            for shape in slide.findall(".//{*}sp"):
                element = shape.find(".//{*}ph")
                if element is not None and element.get("type") in {"ftr", "dt", "sldNum", "hdr"}:
                    continue
                value = plain("".join(e.text or "" for e in shape.findall(".//{*}t")))
                if not value:
                    continue
                matches = [ts for ts, text in typed if value == text]
                if matches:
                    matched.append(min(matches))
                else:
                    missing.append(number)
            counts.append(len(matched))
            times.extend(matched)
        if not all(counts):
            raise ValueError("Unlinked page")
        return dict(
            pptx_sha256=digest(path), pages=len(slides),
            matching_text_shapes=counts, unmatched_pages=sorted(set(missing)),
            last_matching_input_s=round(max(times) - actions[0]["start"], 3),
            direct_pictures=pictures,
        )


def inspect_run(info, directory):
    folder = RUNS / info["summary"]
    meta = folder / "bench_summary.json"
    if digest(meta) != info["sha256"]:
        raise ValueError("Summary changed")
    summary = json.loads(meta.read_text())
    events = folder / "events.jsonl"
    history = [json.loads(line) for line in events.read_text().splitlines()]
    if history[0]["text"] != summary["instruction"] or history[0]["kind"] != "user_input":
        raise ValueError("Different task")
    t0 = history[0]["ts"]
    last = datetime.fromisoformat(summary["ended_at"]).timestamp()
    if abs(last - t0 - summary["total_s"]) > 0.25 or history[-1]["ts"] > last + 0.25:
        raise ValueError("Clock mismatch")
    actions = [dict(e, start=t0) for e in history if e["kind"] == "fast_action"]
    if len(actions) != summary["steps_count"]:
        raise ValueError("Missing actions")
    transport = folder / "terra_transport.jsonl"
    models = {e["model"] for line in transport.open() if "model" in (e := json.loads(line))}
    urls = [a["ts"] for a in actions if any(r["verb"] == "open_url" for r in a["results"])]
    report = dict(
        id=info["summary"], status=summary["runtime_status"], seconds=summary["total_s"],
        steps=len(actions), models=sorted(models), observer=summary["observer"],
        median_ttft_ms=statistics.median(a["ttft_ms"] for a in actions),
        first_open_url_return_s=round(min(urls) - t0, 3) if urls else None,
        events_sha256=digest(events), transport_sha256=digest(transport),
    )
    # Only consider project artifacts with both a matching requested filename
    # and matching birth/last-modified times. Never parse unrelated documents.
    requested = {plain(x["args"]["text"]).removesuffix(".pptx")
                 for a in actions for x in a["results"] if x["verb"] == "type"}
    for path in directory.glob("*.pptx"):
        if path.is_symlink() or plain(path.stem).removesuffix(".pptx") not in requested:
            continue
        stat = path.stat()
        if not t0 <= stat.st_birthtime <= stat.st_mtime <= last:
            continue
        if "artifact" in report:
            raise ValueError("Ambiguous match")
        report["artifact"] = dict(
            created_s=round(stat.st_birthtime - t0, 3),
            modified_s=round(stat.st_mtime - t0, 3),
            **package(path, actions),
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_directory", type=Path, help="location of original, unmodified .pptx files on macOS")
    args = parser.parse_args()
    for info in csv.DictReader(MANIFEST.open()):
        print(json.dumps(inspect_run(info, args.artifact_directory), ensure_ascii=False))
