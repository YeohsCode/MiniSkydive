"""Audit actual Impress attempts from local logs. Never grant a visual pass automatically."""

import argparse
import hashlib
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] / "runs/stream-decision/presentations"


def require(value, msg):
    if not value:
        raise ValueError(msg)


def score(path, manifest):
    raw = path.read_bytes()
    rows = list(map(json.loads, raw.splitlines()))

    def all_events(kind):
        return [r for r in rows if r["event"] == kind]

    def one(kind):
        (item,) = all_events(kind)
        return item

    plan = one("plan")
    require(
        plan["manifest"] == hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "Unexpected measured version",
    )
    result = dict(arm=plan["arm"], source_sha256=hashlib.sha256(raw).hexdigest())
    if not all_events("begin"):
        return dict(**result, preflight=one("abort")["kinds"])
    require(
        one("ready")["state"]["title"] == "Select a Template" and not one("baseline_inventory")["files"],
        "Unexpected initial state",
    )
    begin = one("begin")
    (prompt,) = [
        s[2:]
        for s in (HERE.parent / "macarena/observer_eval/revisions/SLIDES.md").read_text().splitlines()
        if s.startswith("> ")
    ]
    require(begin["instruction"] == prompt, "Prompt changed")
    stop = one("end")
    source = {r["frame"]: r["callback"] for r in all_events("source")}
    (last,) = [r for r in all_events("evidence") if r["kind"] == "final"]
    require(
        last["frame"] == one("final")["frame"] and source[last["frame"]] == last["callback"] > stop["ns"],
        "No fresh terminal evidence",
    )
    require(abs((stop["ns"] - begin["ns"]) / 1e9 - stop["seconds"]) < 0.02, "Clock mismatch")
    attempts = all_events("dispatch")
    receipts = all_events("receipt")
    returns = all_events("input_returned")
    require(len(receipts) == len(returns) <= len(attempts), "Unpaired input")

    def time_of(clock):
        return round((clock - begin["ns"]) / 1e9, 3)

    steps = []
    for i, action in enumerate(attempts):
        item = dict(verb=action["verb"], at_s=time_of(action["ns"]), received=i < len(receipts))
        if "x" in action:
            item["point"] = [action["x"], action["y"]]
        if i < len(receipts):
            r = receipts[i]
            require(
                r["before"] == action["frame"]
                and action["ns"] < returns[i]["at"] < source[r["after"]] <= r["ns"],
                "Stale feedback",
            )
            item["video_s"] = time_of(source[r["after"]])
            item["title"] = all_events("foreground")[i].get("title")
        steps.append(item)
    saved = one("saved_files")
    packages = all_events("package")
    views = all_events("check_page")
    engine = one("engine")
    require(engine["model"] == {"S35": "S35", "M55": "MiniCPM-o-5.5"}[plan["arm"]], "Wrong backend")
    return dict(
        **result,
        version=one("install")["version"],
        prepare_s=-time_of(plan["ns"]),
        startup_s=round(engine["startup"], 3),
        steps=steps,
        status=stop["status"],
        stop_s=time_of(stop["ns"]),
        checked_s=time_of(one("checked")["ns"]),
        failure=[r["kinds"] for r in all_events("failure")],
        title=one("final")["state"]["title"],
        frame=last["frame"],
        frame_sha256=last["digest"],
        placeholder=any("click to add" in s.casefold() for s in last["english"]),
        listed=len(saved["files"]),
        unavailable=sorted(saved["unavailable"]),
        packages=len(packages),
        verified_pages=len(views),
        eligible_for_review=bool(
            stop["status"] == "claimed"
            and len(views) == 3
            and any(p["kind"] == "pptx" and len(p["pages"]) == 3 for p in packages)
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-fix", action="store_true")
    args = parser.parse_args()
    root = ROOT.parent / "presentation-input" if args.input_fix else ROOT
    manifest = HERE / ("presentation_input.sha256" if args.input_fix else "presentation.sha256")
    data = []
    for arm in ("S35", "M55"):
        series = [score(p, manifest) for p in sorted((root / arm).glob("*/events.jsonl"))]
        require(
            series and "status" in series[-1] and all("preflight" in row for row in series[:-1]),
            "Repeated or missing submission",
        )
        data.extend(series)
    print(json.dumps(data, indent=2))
