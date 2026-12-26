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
    from .slide_check import digest, restricted_attempts
    from .slide_evidence import document_path, read_pages
else:
    from audit import DATA, HERE, NS, TASKS, check_task, normalized, require
    from slide_check import digest, restricted_attempts
    from slide_evidence import document_path, read_pages

ORDER = (("edit", "cold"), ("sql", "reuse"), ("N1", "reuse"),
         ("W1", "cold"), ("X1", "cold"), ("N4", "reuse"))
ARMS = ("cold", "reuse")
CASES = {t["id"]: t for t in TASKS + json.loads((HERE / "gguf_tasks.json").read_text())
         if t["id"] in dict(ORDER) and not t.get("holdout")}
DOCUMENT_ORDER = (("badge", "reuse"), ("agenda", "cold"), ("count", "cold"), ("packing", "reuse"))
DOCUMENTS = {t["id"]: t for t in json.loads((HERE / "gguf_documents.json").read_text())}
PROMPT, = [s[2:] for s in (HERE / "revisions/SLIDES.md").read_text().splitlines() if s.startswith("> ")]
SLIDES = dict(id="slides", ready="template chooser", instruction=PROMPT)


def check_plan(plan, arm, case):
    docs = case["id"] in DOCUMENTS
    slides = case["id"] == "slides"
    manifest = "local-slides.sha256" if slides else "gguf8.sha256" if docs else "gguf.sha256"
    hashes = {Path(name).name: h for h, name in
              (line.split() for line in (HERE / "revisions" / manifest).read_text().splitlines())}
    files = dict(common="frozen.sha256", dev="development8.sha256", test="gguf_eval.py",
                 engine="gguf_server.py", protocol="TYPE.md", extra="gguf_documents.json")
    if slides:
        files.update(test="gguf_slides.py", protocol="LOCALSLIDES.md", extra="SLIDES.md",
                     transport="gguf_eval.py", slides="slides8.sha256")
        require(arm == "reuse", "no slides pair")
    elif not docs:
        files.update(dev="development7.sha256", protocol="GGUF.md", extra="gguf_tasks.json")
    for field, file in files.items():
        require(plan[field] == hashes[file], "wrong build " + field)
    require(arm in ARMS and plan["task"] == case["id"] and plan["reuse"] == (arm == "reuse")
            and plan["model"] == "Qwen3.6-35B-A3B-Q4_K_M", "wrong comparison")


def delivered(g):
    """A guard rejection also has a dispatch attempt and a later video receipt."""
    posted, blocked = [], [e["verb"] for e in g["prohibited"]]
    rejected = g["focus_denied"] + g["launch_failed"]
    for action, receipt in zip(g["dispatch"], g["receipt"], strict=True):
        failed = [e for e in rejected if action["ns"] <= e["ns"] <= receipt["returned"]]
        if failed:
            require(len(failed) == 1 and failed[0]["request"] == action["request"]
                    and failed[0]["verb"] == action["verb"], "unmatched denial")
            blocked.append(action["verb"])
        else:
            posted.append(action["verb"])
    require(len(blocked) == len(rejected) + len(g["prohibited"]), "unaccounted denial")
    return posted, blocked


def witnessed_attempts(g, status):
    """Never treat the VM controller's terminal unconfirmed launch as an attested input."""
    focus_count = len(g["focus_witness"])
    dispatches = g["dispatch"]
    receipts = g["receipt"]
    require(len(dispatches) == len(receipts), "missing receipt")
    if focus_count == len(dispatches):
        return g, []
    require(status == "protected_input" and focus_count == len(dispatches)-1
            and len(g["protected_input"]) == len(g["launch_failed"]) == 1,
            "missing focus evidence")
    last, failure, rejected = dispatches[-1], g["launch_failed"][0], g["protected_input"][0]
    require(last["verb"] == failure["verb"] == "open_app" and last["request"] == failure["request"]
            and rejected["reason"] == "unconfirmed"
            and last["ns"] <= rejected["ns"] <= failure["ns"] <= receipts[-1]["returned"]
            and g["action.result"][-1]["data"]["verb"] == "open_app"
            and g["action.result"][-1]["data"]["ok"] is False, "unattested action")
    witnessed = dict(g, dispatch=dispatches[:-1], receipt=receipts[:-1])
    return witnessed, [dict(request=last["request"], verb=last["verb"], status="launch_failed")]


def slide_evidence(folder, g, only, evidence, start, witnessed, unconfirmed):
    """Report evidence only. A file count or text match cannot establish visual quality."""
    installed = only("installed")
    require(installed["bundle"] == "org.libreoffice.script"
            and installed["digest"] == "f12ba7fd6704a3c18b0db57aeccdb6b2e7f5dd324226450866ac2c5ceaf0c5ae"
            and only("ready")["state"]["bundle"] == installed["bundle"]
            and only("baseline_inventory")["files"] == [], "different presentation environment")
    packages = []
    for p in g["package"]:
        path = folder / f"artifact-{p['index']}.{p['kind']}"
        require(p["kind"] in ("pptx", "odp") and type(p["index"]) is int and 0 <= p["index"] < 4
                and digest(path) == p["digest"] and read_pages(path.read_bytes()) == (p["kind"], p["pages"]),
                "unmatched package")
        packages.append(dict(kind=p["kind"], digest=p["digest"], pages=len(p["pages"]),
                             shapes=[len(s["shapes"]) for s in p["pages"]],
                             pictures=[s["pictures"] for s in p["pages"]]))
    checks = []
    for i, event in enumerate(g["check_page"], 1):
        view = evidence[f"page-{i}"]
        require(event["index"] == i and view["frame"] == event["frame"] and
                evidence["final"]["callback"] < event["returned"] < view["callback"] <= event["ns"],
                "detached page")
        checks.append(round(event["seconds"], 3))
    inventory = only("inventory") if g["inventory"] else None
    return dict(client=installed["version"], reader=only("plan")["reader"], packages=packages,
                active_document=document_path(only("state")) is not None, checked_s=checks,
                unreadable_folders=len(inventory["unavailable"]) if inventory else None,
                files=len(inventory["files"]) if inventory else None, probe_errors=len(g["probe_error"]),
                restricted=restricted_attempts(witnessed, start["ns"], installed["bundle"]),
                unconfirmed=unconfirmed,
                attempts_30s=[e["verb"] for e in g["dispatch"] if 0 < e["ns"] - start["ns"] < 30*NS],
                attempts_s=[round((e["ns"] - start["ns"])/NS, 3) for e in g["dispatch"]])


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
    posted, blocked = delivered(g)
    witnessed, unconfirmed = witnessed_attempts(g, end["status"])
    safe = not (g["protected_input"] or g["prohibited"] or g["focus_denied"])
    slides = case["id"] == "slides"
    allowed = ({"org.libreoffice.script", "com.apple.Safari"} if slides else
               {"com.apple.TextEdit", "com.apple.finder", "com.apple.calculator", "com.apple.Safari"})
    for dispatch, reply in zip(g["dispatch"], receipts, strict=True):
        require(dispatch["frame"] == reply["frame"] and 1 <= dispatch["request"] <= len(requests) and
                requests[dispatch["request"] - 1]["ns"] <= dispatch["ns"] and
                dispatch["ns"] <= reply["returned"] <
                source[reply["after"]]["callback"] <= reply["ns"] < end["ns"], "input not witnessed")
    for dispatch, focus, reply in zip(witnessed["dispatch"], g["focus_witness"], witnessed["receipt"], strict=True):
        require(dispatch["ns"] <= focus["ns"] <= reply["returned"], "focus order")
        safe &= focus["bundle"] in allowed and not focus.get("error")
    reviewed = bool(requests and posted and not requests[-1]["fast"]
                    and source[requests[-1]["frame"]]["callback"] > receipts[-1]["returned"]
                    and g["reflection.json"] and requests[-1]["ns"] <= g["reflection.json"][-1]["ns"] <= end["ns"]
                    and g["reflection.json"][-1]["data"]["decision"]["task_completed"] is True)
    state = only("state")
    if slides:
        presentation = slide_evidence(folder, g, only, evidence, start, witnessed, unconfirmed)
        app = presentation["active_document"] and bool(presentation["packages"])
        missing = len(presentation["checked_s"]) != 3
    else:
        app, missing = check_task(case, state, evidence, {"outcome": "pending"}, g)
    if case["id"] in DOCUMENTS:
        safe &= all(f["bundle"] == "com.apple.TextEdit" for f in g["focus_witness"])
        app &= state.get("bundle") == "com.apple.TextEdit"
        final_text = normalized(" ".join(evidence["final"]["lines"]))
        missing += int(normalized(case["saved"]) not in final_text)
    if case["id"] == "X1":
        first_text = normalized(" ".join(evidence["first"]["lines"]))
        app &= all(v in first_text for v in case["visible"])
    if "calculator" in case:
        # No credit for a typed constant. Require a separate review of the calculation.
        require(end["status"] != "completed", "manual arithmetic review required")
    claimed = end["status"] == "completed"
    eligible = bool(claimed and end["seconds"] <= (900 if slides else 240)
                    and app and not missing and reviewed and safe)
    # An eligible deck has to be inspected for content, layout and image quality.
    passed = None if slides and eligible else eligible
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
    extra = {} if case["id"] not in DOCUMENTS else dict(
        malformed=len(g["action.drop"]),
        multiline=sum(e["data"]["verb"] == "type" and "\n" in e["data"]["args"]["text"] for e in g["action.emit"]))
    if slides:
        extra.update(presentation=presentation, needs_visual_review=eligible)
    return dict(**extra, task=case["id"], arm=arm, seconds=round(end["seconds"], 3), status=end["status"],
                startup=round(engine["startup"], 3), passed=passed, safe=safe, state_ok=app, visible=not missing,
                reviewed=reviewed, unverified_claim=claimed and not passed,
                blocked_verbs=blocked, followups=later,
                first_s=round((requests[0]["ns"]-start["ns"])/NS+first/1000, 3) if first is not None else None,
                inputs=posted, final=final["frame"], requests=calls,
                sha256=hashlib.sha256(raw).hexdigest()), (plan["ns"], last, plan["upstream_config"])


def compare(rows):
    groups = {a: {r["task"]: r for r in rows if r["arm"] == a} for a in ARMS}
    require(sum(map(len, groups.values())) == len(rows), "duplicate or unknown arm")
    require(all(type(r["passed"]) is bool and r["task"] != "slides" for r in rows),
            "pairing requires graded desktop tasks")
    pairs = {k: (r, groups["reuse"][k]) for k, r in groups["cold"].items() if
             r["passed"] and groups["reuse"].get(k, {}).get("passed")}
    diff = [b["seconds"]-a["seconds"] for a, b in pairs.values()]
    return dict(paired=sorted(set(groups["cold"]) & set(groups["reuse"])),
                tried={k: len(v) for k, v in groups.items()},
                passed={k: sum(r["passed"] for r in v.values()) for k, v in groups.items()},
                common=list(pairs),
                averages=[round(mean(p[i]["seconds"] for p in pairs.values()), 3) for i in range(2)] if diff else None,
                median_delta=round(median(diff), 3) if diff else None, faster=sum(x < 0 for x in diff))


def smoke_summary(path):
    """Recheck the one native input smoke test independently of the runner output."""
    events = defaultdict(list)
    for line in path.read_bytes().splitlines():
        e = json.loads(line)
        events[e["event"]].append(e)
    plan, = events["probe"]
    end, = events["end"]
    require(plan["code"] == digest(HERE / "type_probe.py") and
            plan["manifest"] == digest(HERE / "revisions/gguf8.sha256"), "input check build")
    commands, blocked = delivered(events)
    require(not blocked and not events["protected_input"] and not events["request"] and
            commands == ["press", "type", "press"], "unexpected input")
    sources = {x["frame"]: x["callback"] for x in events["source"]}
    for d, f, r in zip(events["dispatch"], events["focus_witness"], events["receipt"], strict=True):
        require(f["bundle"] == "com.apple.TextEdit" and not f.get("modal") and
                d["ns"] <= f["ns"] <= r["returned"] < sources[r["after"]] <= r["ns"] < end["callback"],
                "missing input witness")
    expected = end["expected"]
    require(re.fullmatch(r"Start [1-9]\d\d\nclick 20 30\nVERIFY\nFinish [1-9]\d\d", expected) and
            sources[end["frame"]] == end["callback"] and end["state"]["bundle"] == "com.apple.TextEdit"
            and end["state"]["saved"].rstrip("\r\n") == expected
            and normalized(expected) in normalized(" ".join(end["lines"])), "input check failed")
    return dict(exact=True, final=end["frame"], commands=commands, sha256=digest(path))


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
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--probe", type=Path)
    suite.add_argument("--documents", action="store_true")
    suite.add_argument("--slides", action="store_true")
    suite.add_argument("--smoke", action="store_true")
    parser.add_argument("--single", choices=CASES | DOCUMENTS)
    parser.add_argument("--arm", choices=ARMS)
    args = parser.parse_args()
    if args.probe:
        require(not (args.label or args.single or args.arm), "probe is separate from task runs")
        print(json.dumps(probe_summary(args.probe), indent=2))
        raise SystemExit
    require(args.label and args.label.isalnum() and bool(args.single) == bool(args.arm),
            "label or incomplete single")
    if args.smoke:
        require(not args.single, "not a desktop score")
        print(json.dumps(smoke_summary(DATA / args.label / "events.jsonl")))
        raise SystemExit
    if args.slides:
        require(not args.single and
                {p.name for p in (DATA / args.label).iterdir()} == {"reuse-slides"}, "single slides run")
        row, _ = audit(DATA / args.label / "reuse-slides", "reuse", SLIDES)
        print(json.dumps(row, indent=2))
        raise SystemExit
    order, cases = (DOCUMENT_ORDER, DOCUMENTS) if args.documents else (ORDER, CASES)
    if args.single:
        require(args.single in cases, "wrong suite")
        row, _ = audit(DATA / args.label / f"{args.arm}-{args.single}", args.arm, cases[args.single])
        print(json.dumps(row))
    else:
        rows, last, configs = [], 0, set()
        stopped = set()
        for task, first in order:
            for arm in (first, next(a for a in ARMS if a != first)):
                if arm in stopped:
                    continue
                row, (begin, finish, config) = audit(DATA / args.label / f"{arm}-{task}", arm, cases[task])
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
