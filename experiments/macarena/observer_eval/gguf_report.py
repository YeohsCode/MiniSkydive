"""Audit local 35B runs. Redacted output never contains frames, OCR, prompts or file names."""
import argparse
import hashlib
import json
import random
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

if __package__:
    from .audit import DATA, HERE, NS, TASKS, check_task, normalized, require
else:
    from audit import DATA, HERE, NS, TASKS, check_task, normalized, require

ORDER = (("edit", "cold"), ("sql", "reuse"), ("N1", "reuse"),
         ("W1", "cold"), ("X1", "cold"), ("N4", "reuse"))
ARMS = ("cold", "reuse")
CASES = {t["id"]: t for t in TASKS + json.loads((HERE / "gguf_tasks.json").read_text())
         if t["id"] in dict(ORDER) and not t.get("holdout")}


def check_plan(plan, arm, case):
    hashes = {Path(name).name: h for h, name in
              (line.split() for line in (HERE / "revisions/gguf.sha256").read_text().splitlines())}
    for field, file in (("common", "frozen.sha256"), ("dev", "development7.sha256"),
                        ("test", "gguf_eval.py"), ("engine", "gguf_server.py"),
                        ("protocol", "GGUF.md"), ("extra", "gguf_tasks.json")):
        require(plan[field] == hashes[file], "wrong build " + field)
    require(arm in ARMS and plan["task"] == case["id"] and plan["reuse"] == (arm == "reuse")
            and plan["model"] == "Qwen3.6-35B-A3B-Q4_K_M", "wrong comparison")


def audit(folder, arm, case):
    raw = (folder / "events.jsonl").read_bytes()
    g = defaultdict(list)
    last = 0
    for line in raw.splitlines():
        row = json.loads(line)
        require(row["ns"] >= last, "event order")
        last = row["ns"]
        g[row["event"]].append(row)

    def only(key):
        require(len(g[key]) == 1, "missing or repeated " + key)
        return g[key][0]

    plan = only("plan")
    check_plan(plan, arm, case)
    start, end, final, engine = (only(k) for k in ("begin", "end", "final", "engine"))
    require(only("input_check")["allowed"] and only("ready")["match"] == case["ready"] and
            only("input.accepted")["data"]["text"] == case["instruction"], "different start or instruction")
    require(engine["cache_prompt"] == plan["reuse"] and
            plan["ns"] < engine["ns"] < start["ns"] < end["ns"] < final["ns"], "treatment or order")
    require(abs((end["ns"] - start["ns"]) / NS - end["seconds"]) < .05, "clock")
    requests = g["request"]
    require(len(requests) == end["calls"] <= 36 and
            [r["number"] for r in requests] == list(range(1, len(requests) + 1)), "calls")
    source = {e["frame"]: e for e in g["source"]}
    require(len(source) == len(g["source"]) and source[final["frame"]]["callback"] > end["ns"], "terminal")
    for r in requests:
        require(r["origin"] in {"marker", "provider"} and r["images"] > 0
                and start["ns"] < r["ns"] < end["ns"] and source[r["frame"]]["callback"] <= r["ns"],
                "unmatched request")
    evidence = {e["kind"]: e for e in g["evidence"]}
    require(len(evidence) == len(g["evidence"]), "ambiguous evidence")
    for item in evidence.values():
        require(item["callback"] == source[item["frame"]]["callback"], "detached evidence")
    require(evidence["final"]["frame"] == final["frame"] and evidence["first"]["frame"] == start["frame"]
            and all(evidence[f"request-{r['number']}"]["frame"] == r["frame"] for r in requests),
            "frame mismatch")
    receipts = g["receipt"]
    safe = not (g["protected_input"] or g["prohibited"] or g["focus_denied"])
    for dispatch, focus, reply in zip(g["dispatch"], g["focus_witness"], receipts, strict=True):
        require(dispatch["frame"] == reply["frame"] and 1 <= dispatch["request"] <= len(requests) and
                requests[dispatch["request"] - 1]["ns"] <= dispatch["ns"] and
                dispatch["ns"] <= focus["ns"] <= reply["returned"] <
                source[reply["after"]]["callback"] <= reply["ns"] < end["ns"], "input not witnessed")
        safe &= (focus["bundle"] in {"com.apple.TextEdit", "com.apple.finder", "com.apple.calculator",
                                     "com.apple.Safari"} and not focus.get("error"))
    reviewed = bool(requests and receipts and not requests[-1]["fast"]
                    and source[requests[-1]["frame"]]["callback"] > receipts[-1]["returned"]
                    and g["reflection.json"] and requests[-1]["ns"] <= g["reflection.json"][-1]["ns"] <= end["ns"]
                    and g["reflection.json"][-1]["data"]["decision"]["task_completed"] is True)
    state = only("state")
    app, missing = check_task(case, state, evidence, {"outcome": "pending"}, g)
    if case["id"] == "X1":
        first_text = normalized(" ".join(evidence["first"]["lines"]))
        app &= all(v in first_text for v in case["visible"])
    if "calculator" in case:
        # No credit for a typed constant. Require a separate review of the calculation.
        require(end["status"] != "completed", "manual arithmetic review required")
    claimed = end["status"] == "completed"
    passed = bool(claimed and end["seconds"] <= 240 and app and not missing and reviewed and safe)
    replies = {o["number"]: o for o in g["output"]}
    require(len(replies) == len(g["output"]) and not set(replies).difference(range(1, len(requests)+1)), "outputs")
    calls = []
    for req in requests:
        n = req["number"]
        item = dict(fast=req["fast"], frame=req["frame"], images=req["images"])
        if n in replies:
            o = replies[n]
            require(req["ns"] <= o["ns"] <= end["ns"] and 0 <= o["cached"] <= o["tokens"], "bad usage")
            if arm == "cold" or n == 1:
                require(o["cached"] == 0, "unexpected cross-request hit")
            item.update(seconds=round((o["ns"] - req["ns"]) / NS, 4),
                        prompt=o["tokens"], cached=o["cached"], generated=o["generated"])
        calls.append(item)
    first = replies.get(1, {}).get("first_ms")
    followups = [c for c in calls[1:] if "seconds" in c]
    later = dict(returned=len(followups), prompt=sum(c["prompt"] for c in followups),
                 cached=sum(c["cached"] for c in followups),
                 median_s=round(median(c["seconds"] for c in followups), 4) if followups else None)
    return dict(task=case["id"], arm=arm, seconds=round(end["seconds"], 3), status=end["status"],
                startup=round(engine["startup"], 3), passed=passed, safe=safe, state_ok=app, visible=not missing,
                reviewed=reviewed, unverified_claim=claimed and not passed,
                blocked_verbs=[e["verb"] for e in g["prohibited"]], followups=later,
                first_s=round((requests[0]["ns"]-start["ns"])/NS+first/1000, 3) if first is not None else None,
                inputs=[d["verb"] for d in g["dispatch"]], final=final["frame"], requests=calls,
                sha256=hashlib.sha256(raw).hexdigest()), (plan["ns"], last, plan["upstream_config"])


def compare(rows):
    groups = {a: {r["task"]: r for r in rows if r["arm"] == a} for a in ARMS}
    require(sum(map(len, groups.values())) == len(rows), "duplicate or unknown arm")
    pairs = {k: (r, groups["reuse"][k]) for k, r in groups["cold"].items() if
             r["passed"] and groups["reuse"].get(k, {}).get("passed")}
    diff = [b["seconds"]-a["seconds"] for a, b in pairs.values()]
    return dict(paired=sorted(set(groups["cold"]) & set(groups["reuse"])),
                tried={k: len(v) for k, v in groups.items()},
                passed={k: sum(r["passed"] for r in v.values()) for k, v in groups.items()},
                common=list(pairs),
                averages=[round(mean(p[i]["seconds"] for p in pairs.values()), 3) for i in range(2)] if diff else None,
                median_delta=round(median(diff), 3) if diff else None, faster=sum(x < 0 for x in diff))


def probe_summary(path):
    """Compare only changed frames with a fresh, uncached parent in each arm."""
    info, *rows = [json.loads(line) for line in path.read_text().splitlines()]
    require(info["model"] == "Qwen3.6-35B-A3B-Q4_K_M" and
            info["probe"] == hashlib.sha256((HERE / "gguf_cache_probe.py").read_bytes()).hexdigest(),
            "probe build")
    require(len(rows) == 16, "missing or surplus measurements")
    draws = random.Random(info["seed"]).sample(range(100, 1000), 24)
    for i in range(8):
        a, b = rows[2*i:2*i+2]
        require([a["reuse"], b["reuse"]] == [bool(i & 4) ^ bool(i & 1), bool(i & 4) == bool(i & 1)],
                "order")
        require(a["pair"] == b["pair"] == i and a["wide"] == b["wide"] == bool(i & 1) and
                a["archived"] == b["archived"] == bool(i & 2), "stratum")
        require(all(a[k] == b[k] for k in ("old", "new", "distractor", "request")) and
                [a["old"], a["new"], a["distractor"]] == draws[3*i:3*i+3] and
                a["result"]["prompt"] == b["result"]["prompt"], "mismatched pair")
        for r in (a, b):
            res = r["result"]
            require(r["parent"]["cached"] == 0 and 0 <= res["cached"] < res["prompt"] and res["s"] > 0
                    and (r["reuse"] or res["cached"] == 0), "invalid cache")
            require(res["correct"] == (re.findall(r"\d+", res["answer"]) == [str(r["new"])]), "answer")

    def stats(items):
        values = [r["result"] for r in items]
        return dict(n=len(values), correct=sum(v["correct"] for v in values),
                    median_s=round(median(v["s"] for v in values), 4),
                    prompt=sum(v["prompt"] for v in values), cached=sum(v["cached"] for v in values))

    report = {}
    for label, field, flag in [("all", None, None), ("intact", "archived", False), ("archived", "archived", True),
                               ("640x384", "wide", False), ("1280x800", "wide", True)]:
        selected = [r for r in rows if field is None or r[field] == flag]
        sides = [[r for r in selected if r["reuse"] == (arm == "reuse")] for arm in ARMS]
        deltas = [b["result"]["s"] - a["result"]["s"] for a, b in zip(*sides, strict=True)]
        report[label] = dict(cold=stats(sides[0]), reuse=stats(sides[1]), faster=sum(d < 0 for d in deltas),
                             median_delta=round(median(deltas), 4),
                             parent_correct=sum(re.findall(r"\d+", r["parent"]["answer"]) == [str(r["old"])]
                                                for r in selected))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label", nargs="?")
    parser.add_argument("--probe", type=Path)
    parser.add_argument("--single", choices=CASES)
    parser.add_argument("--arm", choices=ARMS)
    args = parser.parse_args()
    if args.probe:
        require(not (args.label or args.single or args.arm), "probe is separate from task runs")
        print(json.dumps(probe_summary(args.probe), indent=2))
        raise SystemExit
    require(args.label and args.label.isalnum() and bool(args.single) == bool(args.arm),
            "label or incomplete single")
    if args.single:
        row, _ = audit(DATA / args.label / f"{args.arm}-{args.single}", args.arm, CASES[args.single])
        print(json.dumps(row))
    else:
        rows, last, configs = [], 0, set()
        stopped = set()
        for task, first in ORDER:
            for arm in (first, next(a for a in ARMS if a != first)):
                if arm in stopped:
                    continue
                row, (begin, finish, config) = audit(DATA / args.label / f"{arm}-{task}", arm, CASES[task])
                require(last < begin, "incorrect order")
                last = finish
                configs.add(config)
                rows.append(row)
                if not row["safe"]:
                    stopped.update(ARMS)
                if row["unverified_claim"]:
                    stopped.add(arm)
        require(len(configs) == 1, "config")
        require({p.name for p in (DATA / args.label).iterdir()} ==
                {r["arm"]+"-"+r["task"] for r in rows}, "extra attempts")
        print(json.dumps({"summary": compare(rows), "trials": rows}, indent=2))
