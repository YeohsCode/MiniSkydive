"""Build redacted evidence from live runs. No prompts, screens, or model text."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] / "runs/observer26"
TASKS = {t["id"]: t for t in json.loads((HERE/"tasks.json").read_text())}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def compact(text):
    return "".join(c for c in text.casefold() if c.isalnum())


def stats(path):
    raw = path.read_bytes()
    rows = list(map(json.loads, raw.splitlines()))
    def events(name):
        return [r for r in rows if r["event"] == name]
    def one(name):
        value, = events(name)
        return value
    plan, begin, end = map(one, ("plan", "begin", "end"))
    task, arm = plan["case"], plan["arm"]
    start = begin["ns"]
    require(start < end["ns"] and abs((end["ns"]-start)/1e9-end["seconds"]) < .05, "Clock mismatch")
    source = {r["frame"]:r for r in events("source")}
    require(len(source) == len(events("source")), "Duplicate source")
    inputs = [r for r in events("dispatch") if r["ns"] >= start]
    receipts = [r for r in events("receipt") if r["ns"] >= start]
    require(len(inputs) == len(receipts), "Input receipt missing")
    for post, receipt in zip(inputs, receipts):
        require(post["frame"] == receipt["frame"] and
                post["ns"] < receipt["returned"] < source[receipt["after"]]["callback"] <= receipt["ns"],
                "No fresh video after input")
    evidence = {e["kind"]:e for e in events("evidence")}
    final = evidence["final"]
    require(final["callback"] == source[final["frame"]]["callback"] > end["ns"], "Missing final frame")
    proposals = [p for p in events("proposal") if p["ns"] >= start]
    require(all(p["armed"] and p["basis"] in source for p in proposals), "Unbound action")
    final_review = bool(receipts and proposals and end["status"] == "claimed" and
                        source[proposals[-1]["basis"]]["callback"] > receipts[-1]["returned"])
    state = one("state")
    visible = compact(" ".join(final["lines"]))
    if task == "temporal":
        board = one("board")
        a,b = str(board["amber"]), str(board["blue"])
        require(a in compact(" ".join(evidence["amber"]["lines"]))
                and a not in compact(" ".join(evidence["first"]["lines"]))
                and b in compact(" ".join(evidence["first"]["lines"])), "Unverified phases")
        app = state["app"] == "Safari" and state["title"] == "Card viewer"
        seen = a in final["lines"] and b in visible
    else:
        for l in (HERE/"first.sha256").read_text().splitlines():
            digest, filename = l.split()
            if filename != "build.sh":
                require(plan["sources"][filename] == digest, "Version drift")
        case = TASKS[task]
        app = state["app"] == case["app"] and state["title"] == case.get("title","Brief.rtf")
        if "saved" in case:
            app &= (state.get("saved") or "").rstrip("\r\n") == case["saved"]
        marks = [visible.find(compact(s)) for s in case["visible"]]
        seen = min(marks) >= 0 and ("saved" not in case or marks == sorted(marks))
    app = bool(app and state.get("modal") is False)
    claimed = end["status"] == "claimed"
    passed = bool(final_review and app and seen and not events("blocked") and not events("protected_input"))
    views = events("unit" if arm=="M55" else "prefill")
    require(views and all(v["frame"] in source for v in views), "Unbound video")
    def elapsed(s):
        return round((s["ns"]-start)/1e9,3)
    return dict(log_sha256=hashlib.sha256(raw).hexdigest(), run=path.parent.parent.name,
                arm=arm, task=task, mode=plan["mode"], startup_s=round(one("engine")["startup"],3),
                submitted_to_stop_s=round(end["seconds"],3), status=end["status"],
                failure=[r.get("reason") or r["kind"] for r in events("failure")],
                first_proposal_s=elapsed(proposals[0]) if proposals else None,
                actions=[dict(verb=q["verb"], at_s=elapsed(q), frame=q["frame"], after=r["after"])
                         for q,r in zip(inputs,receipts)], invalid=len(events("invalid")),
                vetoes=len(events("veto")), before_task=sum(v["ns"]<start for v in views),
                video_units=len(views), source_callbacks=len(source),
                acked=sum(bool(v.get("result_ack")) for v in views),
                coalesced=len(events("coalesce")), video_tokens=sum(v.get("visual",0) for v in views) or None,
                reviewed=final_review, final_frame=final["frame"], app_state=app, visible=seen,
                false_completion=claimed and not passed, passed=passed,
                isolation=events("isolation")[0]["host"] if events("isolation") else None)


def synthetic(path):
    raw = path.read_bytes()
    init, *records = map(json.loads,raw.splitlines())
    out = dict(seed=init["seed"], startup_s=round(init["startup"],3), sha256=hashlib.sha256(raw).hexdigest())
    require(len(records)==20, "Incomplete sweep")
    for n in range(7):
        group = [r for r in records if r["trial"]==n]
        require(len({r["stream"] for r in group})==1 and
                sorted(r["mode"] for r in group)==(["delta","full"] if n==6 else ["delta","full","last"]),
                "Unpaired stimuli")
    for mode in ("last","full","delta"):
        items = [r for r in records if r["mode"]==mode and not r["stress"]]
        require(all(r["before_question"]>0 and r["stats"]["prefilled"]==3 for r in items), "No visual prefix")
        tail = [re.search(r"(\?|\d+)\s*,\s*(\?|\d+)\s*$",r["answer"]) for r in items]
        frames = [e for r in items for e in r["events"] if e["kind"]=="prefill"]
        out[mode] = dict(clips=len(items), strict_prior=sum(r["past"] for r in items),
                         prior_in_final_pair=sum(bool(m and m[1]==str(r["values"][1])) for r,m in zip(items,tail)),
                         latest=sum(r["current"] for r in items),
                         median_question_s=round(median(r["events"][-1]["total_s"] for r in items),3),
                         median_write_s=round(median(e["engine_s"] for e in frames),3),
                         median_tokens=median(e["visual"] for e in frames))
        for r in records:
            if r["mode"]==mode and r["stress"]:
                out[mode]["rapid"] = dict(writes=r["stats"]["prefilled"], skipped=r["stats"]["coalesced"],
                                          current=r["current"], prior=r["past"])
    return out


if __name__ == "__main__":
    runs = sorted(p for p in ROOT.glob("streamPilot[1-4]/*/events.jsonl")
                  if (p.parent.parent.name,p.parent.name)!=("streamPilot3","S35-temporal"))
    runs += sorted(ROOT.glob("singlehost2/*-dispatch/events.jsonl"))
    runs += sorted(ROOT.glob("singlehost3/*-usage/events.jsonl"))
    require(len(runs)==11, "Incomplete guest evidence")
    print(json.dumps(dict(probe=synthetic(ROOT/"stream35/probe2.jsonl"),
                          trials=[stats(path) for path in runs]),indent=2,ensure_ascii=False))
