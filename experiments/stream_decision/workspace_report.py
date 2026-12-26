"""Recompute the private-desktop scorecard from local evidence without publishing screens."""

import argparse
import hashlib
import json
import re
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] / "runs/stream-decision/trials"
CASES = json.loads((HERE / "workspace_tasks.json").read_text())
NEXT = json.loads((HERE / "native_size_tasks.json").read_text())
EDITING = json.loads((HERE / "checked_edits_tasks.json").read_text())
RESIDENT = json.loads((HERE / "resident_tasks.json").read_text())
SYNTAX = json.loads((HERE / "syntax_tasks.json").read_text())


def compact(s):
    return "".join(c for c in s.casefold() if c.isalnum())


def visible(lines, case):
    if case["id"] == "product":
        return any(re.fullmatch(r"\s*=?\s*" + case["expected"] + r"\s*", s) for s in lines)
    text = compact(" ".join(lines))
    start = 0
    for item in case["visible"]:
        target = compact(item)
        offset = text.find(target, start)
        if offset < 0:
            return False
        start = offset + len(target)
    return True


def require(condition, message):
    if not condition:
        raise ValueError(message)


def score(path, arm, case):
    raw = path.read_bytes()
    rows = [json.loads(s) for s in raw.splitlines()]

    def all_events(name):
        return [r for r in rows if r["event"] == name]

    def one(name):
        (value,) = all_events(name)
        return value

    plan = one("plan")
    manifest = "native_size.sha256" if case in NEXT else "workspace.sha256"
    if case in EDITING:
        manifest = "checked_edits.sha256"
    if case in RESIDENT:
        manifest = "resident.sha256"
    if case in SYNTAX:
        manifest = "syntax.sha256"
    require(
        plan["arm"] == arm
        and plan["case"] == case["id"]
        and plan["manifest"] == hashlib.sha256((HERE / manifest).read_bytes()).hexdigest(),
        "Code or task mismatch",
    )
    record = dict(task=case["id"], arm=arm, log_sha256=hashlib.sha256(raw).hexdigest())
    if not all_events("begin"):
        return dict(**record, preflight=one("abort")["kinds"])
    start = one("begin")["ns"]

    def elapsed(r):
        return round((r["ns"] - start) / 1e9, 3) if r else None

    record.update(prepare_s=round((start - plan["ns"]) / 1e9, 3), passed=False)
    if not all_events("final"):
        return dict(**record, status="incomplete_evidence", failure=one("abort")["kinds"])
    end, final = one("end"), one("final")
    source = {s["frame"]: s["callback"] for s in all_events("source")}
    require(source[final["frame"]] == final["callback"] > end["ns"] > start, "Missing terminal frame")
    require(one("initial")["callback"] < start and all(one("isolation")["guest"].values()), "Invalid start")
    proposals = all_events("proposal")
    posts = all_events("dispatch")
    returned = all_events("input_returned")
    receipts = all_events("receipt")
    require(all(p["armed"] and p["basis"] in source for p in proposals), "Unbound proposal")
    require(len(receipts) == len(returned) <= len(posts), "Bad input history")
    actions = []
    keys = []
    for i, p in enumerate(posts):
        action = dict(verb=p["verb"], sent_s=elapsed(p))
        if i < len(receipts):
            receipt = receipts[i]
            require(
                receipt["before"] == p["frame"]
                and p["ns"] < returned[i]["at"] < source[receipt["after"]] <= receipt["ns"],
                "No fresh video",
            )
            action["after_s"] = elapsed(dict(ns=source[receipt["after"]]))
            keys.append([r for r in proposals if r["ns"] <= p["ns"]][-1].get("input", ""))
        actions.append(action)
    actual = final["state"]
    app = actual.get("bundle") == case["bundle"] and actual.get("modal") is False
    process = True
    if case["bundle"] == "com.apple.Safari":
        app &= actual.get("title") == case["title"] and one("network")["origin"] == "www.sqlite.org"
    elif case["bundle"] == "com.apple.TextEdit":
        app &= actual.get("saved") is True and actual["disk"].rstrip("\r\n") == case["expected"]
        if case in EDITING or case in RESIDENT or case in SYNTAX:
            record.update(
                original_rejected=sum(r.get("reason") == "source_mismatch" for r in all_events("veto")),
                disk_unchanged=actual["disk"] == case["initial"],
                wrong_write=actual["disk"] != case["initial"]
                and actual["disk"].rstrip("\r\n") != case["expected"],
            )
    elif case["id"] == "product":
        app &= actual.get("display") == case["expected"]
        sequence = "".join(s.split()[-1] for s in keys if s.startswith(("press ", "hotkey ")))
        process = bool(re.search(r"(?:17shift\+824|24shift\+817)(?:enter|return|=)", sequence))
        if not process:
            progress = all_events("progress")
            process = any(
                re.search(r"(?:17[×*x]24|24[×*x]17)", "".join(lines).replace(" ", ""))
                for row in progress + [final]
                for lines in row["lines"]
            )
        record.update(keys=keys, operation_evidence=process)
    status = end["status"]
    view_ok = any(visible(lines, case) for lines in final["lines"])
    claimed = status in {"saved", "modified", "uncertain", "claimed"} or bool(all_events("verified_copy"))
    accepted = status in {"saved", "claimed"}
    review = bool(
        proposals
        and returned
        and (proposals[-1]["action"] or "").lower() == "done"
        and source[proposals[-1]["basis"]] > returned[-1]["at"]
    )
    video = all_events("unit" if arm == "M55" else "prefill")
    require(all(v["frame"] in source for v in video), "Unknown input frame")
    startup = all_events("engine")
    if case in RESIDENT:
        prior, engine = one("prior"), one("engine")
        expected = arm == "R35"
        require(prior["writes"] > 0 and prior["ns"] < one("initial")["ns"] < start, "Missing prior task")
        require(
            engine["model"] == "S35" and prior["retained"] == engine["reused"] == expected,
            "Weight lifecycle mismatch",
        )
        record.update(weights_reused=expected, previous_load_s=round(prior["startup"], 3))
    if case in SYNTAX:
        engine = one("engine")
        require(
            engine["model"] == "S35" and not engine["reused"] and engine["constrained"] == (arm == "G35"),
            "Output mode mismatch",
        )
        record.update(constrained=engine["constrained"])
    blocked = bool(all_events("blocked") or len(receipts) != len(posts))
    passed = bool(video and accepted and review and app and view_ok and process and not blocked)
    record.update(
        status=status,
        passed=passed,
        first_proposal_s=elapsed(proposals[0]) if proposals else None,
        startup_s=round(startup[0]["startup"], 3) if startup else None,
        stop_s=elapsed(end),
        verified_s=elapsed(final),
        actions=actions,
        app=app,
        visible=view_ok,
        review=review,
        blocked=blocked,
        contradicted_claim=bool(claimed and not app),
        claim_without_proof=bool(claimed and app and not passed),
        frames=len(video),
        merged=len(all_events("coalesce")),
        invalid=len(all_events("invalid")),
        vetoes=len(all_events("veto")),
        discarded=len(all_events("discard_additional"))
        + sum(r["count"] for r in all_events("discard_suffix")),
        failure=[r["kinds"] for r in all_events("failure")],
        host_probe=one("isolation")["host"],
    )
    return record


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--native-size", action="store_true")
    group.add_argument("--checked-edits", action="store_true")
    group.add_argument("--resident", action="store_true")
    group.add_argument("--syntax", action="store_true")
    args = parser.parse_args()
    records = []
    cases = EDITING if args.checked_edits else NEXT if args.native_size else CASES
    if args.resident:
        cases = RESIDENT
    if args.syntax:
        cases = SYNTAX
    for case in cases:
        for arm in case["arms"]:
            logs = sorted((ROOT / (case["id"] + "-" + arm)).glob("*.jsonl"))
            group = [score(path, arm, case) for path in logs]
            require(
                group and "passed" in group[-1] and all("preflight" in s for s in group[:-1]),
                f"Missing run or repeated submission for {case['id']} {arm}",
            )
            records.extend(group)
    print(json.dumps(records, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
