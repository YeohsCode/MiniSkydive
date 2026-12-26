"""Verify raw slide runs locally. The export contains timing, not an automatic quality grade."""

import argparse
import hashlib
import json
from collections import defaultdict

if __package__:
    from .audit import COMMON, DATA, HERE, NS, check_signals, intervals, observer_stats, require, timeline
    from .slide_evidence import document_path, read_pages
else:
    from audit import COMMON, DATA, HERE, NS, check_signals, intervals, observer_stats, require, timeline
    from slide_evidence import document_path, read_pages


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restricted_attempts(events, start, client):
    """Reconstruct the actual pre-input focus, independently of URL/app launch checks."""
    found = []
    dispatch = events["dispatch"]
    focus = events["focus_witness"]
    receipts = events["receipt"]
    require(len(dispatch) == len(focus) == len(receipts), "missing input evidence")
    for index, (d, witness, r) in enumerate(zip(dispatch, focus, receipts), 1):
        require(d["ns"] <= witness["ns"] <= r["returned"], "unmatched pre-input witness")
        if witness.get("bundle") not in {client, "com.apple.Safari"} or witness.get("error"):
            found.append(dict(index=index, request=d["request"], action=d["verb"],
                              seconds=round((d["ns"] - start) / NS, 3), bundle=witness.get("bundle"),
                              blocked=any(d["ns"] <= b["ns"] <= r["returned"]
                                          for b in events.get("protected_input", ()))))
    return found


def history(rows):
    """Disjoint request intervals including calls that never yielded a token."""
    calls = []
    current = None
    for row in rows:
        event = row["event"]
        if current is not None:
            elapsed = round((row["ns"] - current["ns"]) / NS, 3)
            call = calls[-1]
            if event == "first_visible" and call["first_s"] is None:
                call["first_s"] = elapsed
            if event == "transport_notice":
                call["notices"].append(row.get("category"))
            if event in {"request", "end", "terra_failure", "terra_output"}:
                call.update(seconds=elapsed, stop=event)
                if event == "terra_output":
                    usage = row.get("usage") or {}
                    call.update(input_tokens=usage.get("inputTokens"),
                                cached=usage.get("cachedInputTokens"), output_tokens=usage.get("outputTokens"))
                current = None
        if event == "request":
            current = row
            calls.append(dict(number=row["number"], fast=row["fast"], images=row["images"],
                              first_s=None, notices=[]))
        if event == "end":
            break
    require(current is None, "request without stop")
    return calls


def read(folder, arm, pilot):
    path = folder / "events.jsonl"
    result = json.loads((folder / "result.json").read_text())
    checksum = digest(path)
    require(result["events_sha256"] == checksum, "mismatched original events")
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    g = defaultdict(list)
    for r in rows:
        g[r["event"]].append(r)

    def single(name):
        require(len(g[name]) == 1, "expected one " + name)
        return g[name][0]

    cfg = single("config")
    start = single("begin")["ns"]
    finish = single("end")
    stop = finish["ns"]
    require(cfg["upstream"] == "19013b5915ab38c379f2b08d48a160fa17e654bd"
            and cfg["pilot"] == pilot and cfg["arm"] == result["arm"] == arm
            and not cfg["reuse"] and cfg["model"] == "gpt-6.1-terra" and cfg["effort"] == "low"
            and cfg["steps_limit"] == cfg["calls_limit"] == 36 and cfg["seconds_limit"] == 900,
            "wrong treatment")
    require(single("input.accepted")["data"]["text"] == cfg["instruction"], "different submitted text")
    if not pilot:
        version = cfg.get("version")
        manifest = f"slides{version}.sha256" if version in (6, 7, 8) else "slides.sha256"
        prompt, = [s[2:] for s in (HERE / "revisions/SLIDES.md").read_text().splitlines() if s.startswith("> ")]
        require(cfg["instruction"] == prompt and
                cfg["manifest"] == result["manifest"] == digest(HERE / "revisions" / manifest),
                "different prompt or protocol")
    require(finish["seconds"] == result["seconds"] and finish["status"] == result["status"]
            and abs(finish["seconds"] - (stop - start) / NS) < .01, "elapsed time mismatch")
    require(0 < len(g["request"]) == result["calls"] == finish["calls"] <= 36
            and all(e["model"] == cfg["model"] for e in g["terra_start"])
            and not any(e["reused"] for e in g["thread_prepare"]), "request mismatch")
    inst = single("installed")
    ready = single("ready")
    require(ready["state"]["bundle"] == inst["bundle"] and ready["ns"] < start, "wrong initial app")
    state = single("state")
    require(all(state[k] == v for k, v in result["state"].items()), "terminal state mismatch")
    path = document_path(state)
    info = g["inventory"][0].get("current_metadata") if g["inventory"] else None
    frames = {e["frame"]: e["callback"] for e in g["source"]}
    views = {e["kind"]: e for e in g["evidence"]}
    for e in views.values():
        require(frames[e["frame"]] == e["callback"], "unmatched OCR frame")
    require(views["first"]["callback"] < start < stop < views["final"]["callback"], "invalid views")
    require(views["final"]["frame"] == single("final")["frame"], "wrong terminal view")
    restricted = restricted_attempts(g, start, inst["bundle"])
    for d, r in zip(g["dispatch"], g["receipt"]):
        require(d["frame"] == r["frame"] and start < d["ns"] <= r["returned"] < frames[r["after"]]
                <= r["ns"] < views["final"]["callback"], "invalid dispatch evidence")
    if arm == "B":
        observer = single("observer")
        require(cfg["observer"] == "efficientstream-mlx" and observer["fps"] == 4 and observer["chunk_ms"] == 500
                and observer["revision"] == "a21fc245c09b9f65e466e5d7b9c08e86eb57f6e1"
                and observer["bits"] == 4 and observer["compact"] is True
                and observer["startup"] == result["startup"] and g["commit"], "missing observer")
        check_signals(g, observer, frames)
    else:
        require(cfg["observer"] is None and not any(g[k] for k in ("observer", "commit", "veto", "hint"))
                and result["startup"] == 0, "unexpected observer")
    packages = []
    for package in g["package"]:
        doc = folder / f"artifact-{package['index']}.{package['kind']}"
        require(digest(doc) == package["digest"] and read_pages(doc.read_bytes()) == (package["kind"], package["pages"]),
                "file not matched to post-run read")
        packages.append(dict(kind=package["kind"], sha256=digest(doc),
                             text_shapes=[len(e["shapes"]) for e in package["pages"]],
                             direct_pictures=[e["pictures"] for e in package["pages"]]))
    checked = []
    for i, event in enumerate(g["check_page"], 1):
        shot = views[f"page-{i}"]
        require(event["index"] == i and shot["frame"] == event["frame"] and
                views["final"]["callback"] < event["returned"] < shot["callback"] <= event["ns"],
                "unmatched page view")
        checked.append(round(event["seconds"], 3))
    spans = intervals(rows, stop)
    history_rows = history(rows)
    require(len(history_rows) == len(g["request"]) and
            abs(sum(c["seconds"] for c in history_rows) - sum(spans.values())) < .021,
            "history mismatch")
    dispatch_seconds = sum(r["returned"] - d["ns"] for d, r in zip(g["dispatch"], g["receipt"])) / NS
    common = tuple(cfg[k] for k in COMMON) + (cfg["manifest"], cfg["reader"], inst["digest"])
    return common, (rows[0]["ns"], rows[-1]["ns"]), dict(
        arm=arm, pilot=pilot, manifest=cfg["manifest"], cli=cfg["cli"], status=finish["status"],
        client=inst["version"], notification=ready["notification"], seconds=round(finish["seconds"], 3),
        startup=round(result["startup"], 3), fast_s=spans[True], review_s=spans[False],
        calls=len(g["request"]), fast=sum(r["fast"] for r in g["request"]),
        retries=sum(bool(r.get("will_retry")) for r in g["transport_notice"]),
        outputs=len(g["terra_output"]), inputs=len(g["dispatch"]),
        unmapped=sum(r.get("frame") is None for r in g["request"]), denied=len(g["focus_denied"]),
        errors=len(g["terra_failure"]), runtime_errors=len(g["error"]), outside=len(g["prohibited"]),
        restricted_attempts=restricted,
        input_violation=bool(g["prohibited"] or any(not a["blocked"] for a in restricted)),
        hints=len(g["hint"]), vetoes=len(g["veto"]),
        dispatch_s=round(dispatch_seconds, 3), history=history_rows,
        first_input=round((g["dispatch"][0]["ns"]-start) / NS, 3) if g["dispatch"] else None,
        first_output=round((g["first_visible"][0]["ns"]-start) / NS, 3) if g["first_visible"] else None,
        captured=single("capture_stats")["stats"], packages=packages, checks=checked,
        terminal_suffix=path.suffix if path is not None else None, terminal_modal=state.get("modal"),
        current_size=info["size"] if info and info.get("regular") else None,
        probes_failed=len(g["probe_error"]), unreadable=len(g["unread"]),
        observer=observer_stats([r for r in rows if start < r["ns"] < stop]) if arm == "B" else None,
        file_and_views=bool(packages and len(checked) == (1 if pilot else 3) and not g["probe_error"]),
        incomplete=bool(g["probe_error"] or g["unread"] or (finish["status"] == "completed" and
                        (not packages or len(checked) != (1 if pilot else 3)))),
        unavailable=[e.get("unavailable") for e in g["inventory"]],
        **timeline(start, rows, {"sha256": checksum}),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("series")
    p.add_argument("--pilot", action="store_true")
    p.add_argument("--a-only", action="store_true")
    args = p.parse_args()
    require(args.series.isalnum(), "bad label")
    records = []
    configs = set()
    last = 0
    for arm in ("A" if args.pilot or args.a_only else "AB"):
        name = arm + ("-pilot" if args.pilot else "-slides")
        config, times, report = read(DATA / args.series / name, arm, args.pilot)
        require(last < times[0], "overlap or wrong order")
        configs.add(config)
        last = times[1]
        records.append(report)
        print({k: v for k, v in report.items() if k not in ("events", "history", "captured", "manifest")})
    require(len(configs) == 1, "differing common settings")
    if not args.a_only:
        path = HERE / "results" / (args.series + ".jsonl")
        path.write_text("".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records))
