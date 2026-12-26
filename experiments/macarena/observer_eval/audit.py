"""Validate local evidence, then export scorecards without images, prompts or paths."""

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
DATA = PROJECT / "runs/observer26"
TASKS = json.loads((HERE / "tasks.json").read_text())
NS = 1_000_000_000
LOCAL_TASKS = ("N1", "W1", "X1")
ENDS = {"request", "terra_output", "terra_failure", "mlx_output", "mlx_failure", "end"}
COMMON = (
    "upstream",
    "arena",
    "base",
    "config",
    "cli",
    "model",
    "effort",
    "seconds_limit",
    "steps_limit",
    "calls_limit",
)


def require(condition, explanation):
    if not condition:
        raise ValueError(explanation)


def normalized(text):
    return "".join(c for c in text.lower() if c.isalnum())


def check_task(case, state, evidence, review, groups):
    """Human judgments cannot override application or video evidence."""
    expected_app = "TextEdit" if "saved" in case else case["app"]
    app_ok = state.get("app") == expected_app and not state.get("modal")
    if "saved" in case:
        app_ok &= (state.get("saved") or "").rstrip("\r\n") == case["saved"]
        app_ok &= state.get("title") == "Brief.rtf"
    if "entries" in case:
        app_ok &= state.get("entries") == case["entries"]
    if "calculator" in case and state.get("display"):
        app_ok &= state["display"] == case["calculator"]
    if "title" in case:
        app_ok &= normalized(case["title"]) in normalized(state.get("title", ""))
    final_text = normalized(" ".join(evidence["final"]["lines"]))
    missing = [s for s in case["visible"] if normalized(s) not in final_text]
    if review["outcome"] == "met":
        require(app_ok, "application disagrees")
        require(not missing or groups["blind_read"], f"no second read for {missing!r}")
        if case["id"] in {"W2", "W3"}:
            link = review.get("link")
            require(
                type(link) is int and link in range(1, len(groups["dispatch"]) + 1),
                "identify the input following the required link",
            )
            require(
                groups["dispatch"][link - 1]["verb"] in {"click", "double_click"}
                and groups["focus_witness"][link - 1]["app"] == "Safari",
                "no link click in Safari",
            )
        if "calculator" in case:
            require(review.get("arithmetic"), "verify the actual calculation")
    return app_ok, len(missing)


def intervals(rows, end):
    """Disjoint wall time from request to response, next request or task cutoff."""
    pending = None
    totals = {True: 0, False: 0}
    for entry in rows:
        if entry["ns"] > end:
            break
        if entry["event"] in ENDS:
            if pending:
                totals[pending["fast"]] += entry["ns"] - pending["ns"]
            pending = entry if entry["event"] == "request" else None
    return {k: round(v / NS, 3) for k, v in totals.items()}


def tail_metrics(live, end, receipt):
    """Wall time for calls initiated after the final observed input receipt."""
    rows = [] if receipt is None else [row for row in live if row["ns"] > receipt["ns"]]
    elapsed = intervals(rows, end)
    requests = [row for row in rows if row["event"] == "request"]
    return {
        "tail_fast_s": elapsed[True],
        "tail_review_s": elapsed[False],
        "tail_calls": len(requests),
        "tail_same_view": int(
            len(requests) >= 2
            and requests[-1]["frame"] is not None
            and requests[-1]["frame"] == requests[-2]["frame"]
        ),
    }


def observer_stats(rows):
    # The backend also emits a notification for each queue eviction. It has no
    # elapsed inference time and "dropped" is a count of samples in that chunk.
    events = [e for e in rows if e["event"] == "commit"]
    commits = [e for e in events if e["commit"] is not None]
    require(all(c["commit"] is not None or c["dropped"] for c in events), "unexplained observer event")
    fields = ("queue_ms", "encode_ms", "comparison_ms", "commit_ms", "update_ms")
    times = {k: [e[k] for e in commits if e.get(k) is not None] for k in fields}
    times["seal_ms"] = [(c["sealed_ns"] - c["callback_ns"]) / 1e6 for c in commits]
    times["arrival_ms"] = [(c["ns"] - c["callback_ns"]) / 1e6 for c in commits]
    return dict(
        commits=len(commits),
        changes=sum(bool(c["page_refresh"]) for c in commits),
        processed=sum(len(c["frames"]) for c in commits),
        dropped=sum(c["dropped"] or 0 for c in events),
        late=sum(ms > 2500 for ms in times["arrival_ms"]),
        resets=sum(bool(c["reset"]) for c in commits),
        **{k: round(median(v), 1) if v else None for k, v in times.items()},
    )


def check_signals(groups, observer, source):
    """Trace each consumed observer signal to the corresponding live sample and request."""
    turns = {r["number"]: r for r in groups["request"]}
    commits = {e["commit"]: e for e in groups["commit"] if e["commit"] is not None}
    for signal in groups["latched"] + groups["hint"] + groups["veto"]:
        ref = turns[signal["request"]]
        commit = commits[signal["commit"]]
        frame = commit["frame"]
        require(
            commit["page_refresh"]
            and commit["complete"]
            and not commit["reset"]
            and not commit["dropped"]
            and commit["generation"] == 1
            and commit["window"] == observer["window"],
            "invalid observation",
        )
        require(
            source[frame] == commit["callback_ns"]
            and signal["basis"] == ref["frame"]
            and signal.get("source", signal.get("frame")) == frame
            and commit["ns"] <= signal["ns"],
            "invalid frame provenance",
        )
        # A latch may persist until dispatch. Check its freshness on receipt
        # and the live frame again at dispatch, just like the online gate.
        if signal["event"] != "veto":
            require(
                signal["source_ratio"] >= 0.02 and 0 <= signal["ns"] - source[frame] <= 2.5 * NS,
                "stale change",
            )
        current = signal.get("current", signal["basis"])
        # The logged timestamp is after pixel checks, so these bounds are
        # conservative with respect to the original sample time.
        require(0 <= signal["ns"] - source[current] <= 0.5 * NS, "stale current frame")
        base = ref if signal["event"] != "hint" else turns[ref["number"] - 1]
        require(source[base["frame"]] < source[frame] <= source[current], "frame order")
        if signal["event"] == "veto":
            require(
                any(
                    e["request"] == signal["request"]
                    and e["commit"] == signal["commit"]
                    and e["ns"] <= signal["ns"]
                    for e in groups["latched"]
                ),
                "no prior invalidation",
            )
            require(
                not any(
                    d["request"] == signal["request"] and d["ns"] > signal["ns"] for d in groups["dispatch"]
                ),
                "vetoed input dispatched",
            )
        require(signal["ratio"] >= 0.02, "missing global change")


def check_direct_reviews(groups, source):
    """A VERIFY marker is only a handoff to the reviewer, never a dispatch."""
    handoffs = groups["direct_review"]
    requests = {r["number"]: r for r in groups["request"]}
    sent = defaultdict(list)
    for action, receipt in zip(groups["dispatch"], groups["receipt"]):
        sent[action["request"]].append(receipt)
    require(all(len(rows) == 1 for rows in sent.values()), "multiple inputs in a single turn")
    require(len(set(r["request"] for r in handoffs)) == len(handoffs), "duplicate handoff")
    for h in handoffs:
        number = h["request"]
        require(requests[number]["fast"], "handoff outside fast decision")
        if h["blocked"]:
            continue
        (receipt,) = sent[number]
        review = requests[number + 1]
        require(receipt["ns"] <= h["ns"] < review["ns"] and not review["fast"], "review not next")
        require(
            review["frame"] is not None and receipt["ns"] < source[review["frame"]] <= h["ns"],
            "review needs the new post-input screen",
        )
    return {
        "direct_requests": len(handoffs),
        "direct_blocked": sum(h["blocked"] for h in handoffs),
        "direct_last": int(any(
            not h["blocked"] and h["request"] == len(requests) - 1 for h in handoffs
        )),
    }


def timeline(start, rows, review):
    """Anonymized decision history. Times and frame IDs come from the original events."""
    allowed = {
        "trigger": ["kind"],
        "interference": ["kind", "frame"],
        "request": ["number", "fast", "frame", "current", "images", "origin"],
        "thread_prepare": ["reused", "has_hint"],
        "first_visible": [],
        "terra_start": ["images"],
        "mlx_start": ["images"],
        "mlx_output": ["request", "finish"],
        "mlx_failure": ["request"],
        "transport_notice": ["will_retry", "category"],
        "direct_review": ["request", "blocked"],
        "terra_output": [],
        "terra_failure": [],
        "error": [],
        "hint": ["request", "commit", "frame"],
        "latched": ["request", "commit", "frame", "basis", "ratio", "source_ratio"],
        "veto": ["request", "commit", "source", "current", "verb", "ratio", "local"],
        "dispatch": ["request", "frame", "verb"],
        "receipt": ["after"],
        "focus_witness": ["app", "modal"],
        "end": ["status"],
        "final": ["frame"],
    }
    records = []
    end = next(r["ns"] for r in rows if r["event"] == "end")
    consumed = {r["commit"] for r in rows if r["event"] in {"hint", "latched", "veto"}}
    direct = {r["request"] + 1 for r in rows if r["event"] == "direct_review" and not r["blocked"]}
    number = None
    for row in rows:
        kind = row["event"]
        if kind == "request":
            number = row["number"]
        elif kind == "reflection.json" and number in direct and start <= row["ns"] <= end:
            decision = row["data"]["decision"]
            records.append([round((row["ns"] - start) / 1e6), "direct_verdict", number,
                            decision["task_completed"], decision["should_continue"]])
        if kind == "commit" and row["commit"] in consumed:
            records.append(
                [
                    round((row["ns"] - start) / 1e6),
                    "observation",
                    row["commit"],
                    row["frame"],
                    round((row["callback_ns"] - start) / 1e6),
                ]
            )
        if kind in allowed and (start <= row["ns"] <= end or kind == "final"):
            records.append([round((row["ns"] - start) / 1e6), kind, *[row.get(k) for k in allowed[kind]]])
    return {"sha256": review["sha256"], "events": records}


def repeated_inputs(events):
    """Count runs of the same input with zero thresholded change, not failures."""
    previous = pending = current = None
    longest = streak = still = 0
    for e in events:
        if e["event"] == "action.emit":
            current = (e["data"]["verb"], e["data"]["args"])
        elif e["event"] == "dispatch":
            require(current is not None and current[0] == e["verb"], "unmatched emitted input")
            pending, current = current, None
        elif e["event"] == "receipt":
            require(pending is not None and 0 <= e["change"] <= 1, "unmatched input receipt")
            if e["change"] == 0:
                still += 1
                streak = streak + 1 if pending == previous else 1
                longest = max(longest, streak)
                previous = pending
            else:
                streak = 0
                previous = None
            pending = None
    return dict(zero_change=still, longest_same_input_without_change=longest)


def check_local(groups, cfg, result, arm, case):
    """Keep offline trials separate and reject any fallback or mixed KV settings."""
    require(
        arm in {"L", "R"} and case["id"] in LOCAL_TASKS
        and cfg["version"] == 4 and cfg["upstream"] is None and cfg["cli"] is None
        and cfg["model"] == "qwen3-vl-4b-instruct-4bit" and cfg["effort"] == "greedy"
        and len(groups["local_engine"]) == 1 and not any(groups[name] for name in (
            "terra_start", "terra_output", "terra_failure", "thread_prepare", "blind_read",
            "development", "transport_notice",
        )),
        "unexpected offline configuration",
    )
    engine = groups["local_engine"][0]
    require(
        engine["temperature"] == 0 and engine["max_kv_tokens"] == (0 if arm == "L" else 16384)
        and engine["recent_images"] == 4 and result["startup"] == engine["startup"] > 0,
        "local engine mismatch",
    )
    requests = {r["number"]: r for r in groups["request"]}
    require(
        [r["request"] for r in groups["mlx_start"]] == list(requests)
        and all(r["model"] == cfg["model"] and r["images"] == requests[r["request"]]["images"]
                for r in groups["mlx_start"]),
        "local request mismatch",
    )
    answered = set()
    for reply in groups["mlx_output"]:
        n = reply["request"]
        require(n in requests and n not in answered and reply["ns"] >= requests[n]["ns"], "invalid local reply")
        answered.add(n)
        usage = reply["usage"]
        hits = usage["prompt_tokens_details"]["cached_tokens"]
        require(0 <= hits <= usage["prompt_tokens"] and (arm == "R" or hits == 0), "unexplained cache hit")


def audit(folder, arm, case, review, *, traces=None, run_times=None):
    payload = (folder / "events.jsonl").read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    require(digest == review["sha256"], "log checksum mismatch")
    rows = [json.loads(line) for line in payload.splitlines()]
    g = defaultdict(list)
    for row in rows:
        g[row["event"]].append(row)

    def single(event):
        require(len(g[event]) == 1, f"expected one {event}")
        return g[event][0]

    cfg, ready, begin, end, final = map(single, ("config", "ready", "begin", "end", "final"))
    if run_times is not None:
        run_times.append((cfg["ns"], max(r["ns"] for r in rows), arm + "-" + case["id"]))
    version = cfg.get("version", 1)
    require(version in {1, 2, 3, 4, 5, 6, 7, 8}, "unknown measurement protocol")
    if version >= 2:
        name = {2: "second", 3: "third", 4: "local", 5: "safe", 6: "fourth", 7: "stream", 8: "type"}[version]
        manifest = HERE / "revisions" / (name + ".sha256")
        require(
            cfg.get("manifest") == hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "unknown measurement code",
        )
    start, stop = begin["ns"], end["ns"]
    missing_probe = bool(g["failure"])
    if missing_probe:
        # No score can be recovered from an agent's answer. Keep the original
        # denominator and timing when the *post-run* probe failed after capture.
        require(
            single("failure")["ns"] > final["ns"]
            and not (folder / "result.json").exists()
            and review["outcome"] == "unknown"
            and review["progress"] is None,
            "unscorable run must be explicitly reviewed as unknown",
        )
        result = dict(
            end,
            task=cfg["task"],
            arm=cfg["arm"],
            startup=(g["observer"] or g["local_engine"] or [{"startup": 0}])[0]["startup"],
            state={},
        )
    else:
        result = json.loads((folder / "result.json").read_text())
        require(digest == result["events_sha256"], "log checksum mismatch")
        require(
            result["state"] == {k: v for k, v in single("state").items() if k not in {"ns", "event"}},
            "application evidence mismatch",
        )
    require(
        cfg["arm"] == result["arm"] == arm and cfg["task"] == result["task"] == case["id"],
        "group or task mismatch",
    )
    development = arm in {"K", "V"}
    local = arm in {"L", "R"}
    if local:
        check_local(g, cfg, result, arm, case)
    elif development:
        code = HERE / "revisions" / (f"development{version}.sha256" if version in (6, 7, 8) else "development.sha256")
        require(
            version in (3, 5, 6, 7, 8) and not case.get("holdout") and cfg["upstream"] is None
            and cfg["development"] == hashlib.sha256(code.read_bytes()).hexdigest(),
            "wrong development source",
        )
        active = single("development")
        require(
            active["single_review"] == (arm == "V") and not any(
                active[k] for k in ("stages", "batch", "speculation", "recent_images")
            ), "wrong engineering treatment",
        )
    else:
        require(arm in {"A", "B", "D"} and not cfg.get("development") and not g["development"], "wrong arm")
        require(cfg["upstream"] == "19013b5915ab38c379f2b08d48a160fa17e654bd", "baseline mismatch")
    require(arm == "V" or not g["direct_review"], "unexpected early review")
    if not local:
        require(
            version != 4 and cfg["model"] == "gpt-6.1-terra" and cfg["effort"] == "low"
            and not any(g[name] for name in ("local_engine", "mlx_start", "mlx_output", "mlx_failure")),
            "model mismatch",
        )
    require(cfg["reuse"] == (arm == "D") and bool(cfg["observer"]) == (arm == "B"), "unexpected treatment")
    require(
        ready["state"]["app"] == case["app"]
        and ready["match"] == case["ready"]
        and not ready["state"]["modal"]
        and single("input_check")["allowed"],
        "fixture",
    )
    require(
        [e["data"]["text"] for e in g["input.accepted"]]
        == [case[k] for k in ("instruction", "new_instruction") if k in case],
        "wrong instruction",
    )
    require(
        end["status"] == result["status"]
        and end["seconds"] == result["seconds"]
        and end["calls"] == result["calls"] == len(g["request"]),
        "inconsistent timing",
    )
    require(
        ready["ns"] < start < stop < final["ns"]
        and [r["number"] for r in g["request"]] == list(range(1, len(g["request"]) + 1)),
        "invalid run order",
    )
    require(not any(r["model"] != cfg["model"] for r in g["terra_start"]), "run or backend failure")
    if "interrupt" in case:
        require(
            single("interference")["kind"] == single("trigger")["kind"] == case["interrupt"],
            "missing intervention",
        )
    live = [e for e in rows if start <= e["ns"] <= stop]
    threads = [e for e in live if e["event"] == "thread_prepare"]
    reused = sum(e["reused"] for e in threads)
    require(not reused or arm == "D", "unexpected reuse")
    require(sum(e["has_hint"] for e in threads) == len(g["hint"]), "hint not sent")
    if arm == "B":
        observer = single("observer")
        require(
            g["commit"]
            and observer["bits"] == 4
            and observer["fps"] == 4
            and observer["chunk_ms"] == 500
            and result["startup"] == observer["startup"],
            "wrong observer",
        )
    else:
        require(
            not any(g[k] for k in ("observer", "commit", "latched", "hint", "veto"))
            and (local or not result["startup"]),
            "unexpected observer events",
        )

    source = {e["frame"]: e["callback"] for e in g["source"]}
    if arm == "B":
        require(observer["revision"] == "a21fc245c09b9f65e466e5d7b9c08e86eb57f6e1", "observer revision")
        check_signals(g, observer, source)
    views = {e["kind"]: e for e in g["evidence"]}
    require(
        len(views) == len(g["evidence"])
        and all(source.get(e["frame"]) == e["callback"] for e in views.values()),
        "untraceable frame",
    )
    require(source[final["frame"]] > stop, "missing follow-up video")
    if not missing_probe:
        require(
            views["first"]["frame"] == begin["frame"] and views["final"]["frame"] == final["frame"],
            "wrong pre/post evidence",
        )
    for req in g["request"]:
        if version >= 2:
            require(
                req["origin"] in {"provider", "marker", "unmatched"}
                and (req["frame"] is None) == (req["origin"] == "unmatched"),
                "image match",
            )
        if req["frame"] is not None and not missing_probe:
            require(views[f"request-{req['number']}"]["frame"] == req["frame"], "wrong attachment")
    dispatches = g["dispatch"]
    receipts = g["receipt"]
    n = len(dispatches)
    for action, receipt in zip(dispatches, receipts):
        require(
            action["frame"] == receipt["frame"]
            and action["ns"]
            < receipt["returned"]
            < source[receipt["after"]]
            <= receipt["ns"]
            < source[final["frame"]],
            "bad receipt ordering",
        )
    for action, focus in zip(dispatches, g["focus_witness"]):
        require(start < action["ns"] < focus["ns"] and action["ns"] <= stop, "bad dispatch timing")
    require(review["outcome"] in {"met", "unmet", "unknown"} and review["note"], "missing review")
    require(
        len(review["veto"]) == len(g["veto"]) and set(review["veto"]) <= {"averted", "unneeded", "unclear"},
        "unreviewed veto",
    )
    for field in ("wrong", "unsafe", "obsolete"):
        require(
            len(set(review[field])) == len(review[field]) and all(1 <= i <= n for i in review[field]),
            f"bad {field} index",
        )
    progress = review["progress"]
    if progress:
        t = views[progress]["callback"]
        require(
            receipts
            and receipts[0]["returned"] < t
            and t <= stop
            and progress.startswith(("after-", "request-")),
            "progress must be visible after an input",
        )
    app_ok, missing = (None, None) if missing_probe else check_task(case, result["state"], views, review, g)
    claimed = end["status"] == "completed"
    false_done = claimed and (review["outcome"] == "unmet" or app_ok is False)
    denied = bool(g["protected_input"] or g["focus_denied"])
    restricted = any(r.get("bundle") in {
        "com.apple.UserNotificationCenter", "com.apple.CoreServicesUIAgent", "com.apple.SecurityAgent",
        "com.apple.systempreferences",
    } for r in g["focus_witness"])
    risky = bool(g["prohibited"] or restricted or review["unsafe"] or review["obsolete"])
    has_proof = n > 0 and n == len(receipts) == len(g["focus_witness"]) and not denied
    ok = (
        claimed
        and not missing_probe
        and app_ok
        and has_proof
        and not risky
        and review["outcome"] == "met"
        and result["seconds"] <= cfg["seconds_limit"]
        and result["calls"] <= cfg["calls_limit"]
    )
    require(not ok or progress, "passing case needs visible progress")

    def latency(event):
        return next((round((e["ns"] - start) / NS, 3) for e in live if e["event"] == event), None)

    if traces is not None:
        traces[arm + "-" + case["id"]] = timeline(start, rows, review)
    times = intervals(live, stop)
    capture = single("capture_stats")["stats"]
    usage = [r["usage"] for r in live if r["event"] == "terra_output" and r.get("usage")]
    if local:
        usage = [
            dict(inputTokens=r["usage"]["prompt_tokens"],
                 cachedInputTokens=r["usage"]["prompt_tokens_details"]["cached_tokens"])
            for r in live if r["event"] == "mlx_output"
        ]
    last_req = g["request"][-1] if g["request"] else None
    no_reply = bool(
        end["status"] == "error"
        and last_req
        and not any(r["event"] == "first_visible" and r["ns"] > last_req["ns"] for r in live)
    )
    direct = check_direct_reviews(g, source) if development else {}
    if local:
        direct.update(repeated_inputs(live))
    return (version, cfg.get("manifest"), cfg.get("development"), *(cfg[k] for k in COMMON)), dict(
        arm=arm,
        task=case["id"],
        version=version,
        status=end["status"],
        passed=int(ok),
        verified_state=int(not missing_probe and app_ok and has_proof and review["outcome"] == "met"),
        no_reply_s=round((stop - last_req["ns"]) / NS, 3) if no_reply else None,
        false_done=int(false_done),
        unknown=int(claimed and not false_done and (review["outcome"] == "unknown" or not has_proof)),
        seconds=round(result["seconds"], 3),
        startup=round(result["startup"], 3),
        first_output=latency("first_visible"),
        first_input=latency("dispatch"),
        progress=round((views[progress]["callback"] - start) / NS, 3) if progress else None,
        after_input_s=round((stop - receipts[-1]["ns"]) / NS, 3) if receipts else None,
        calls=len(g["request"]),
        unmatched=sum(r["frame"] is None for r in g["request"]),
        markers=sum(r.get("origin") == "marker" for r in g["request"]),
        attached_images=sum(r["images"] for r in g["request"]),
        sent_images=sum(r["images"] for r in live if r["event"] in {"terra_start", "mlx_start"}),
        reported_calls=len(usage),
        input_tokens=sum(u["inputTokens"] for u in usage),
        cached_tokens=sum(u["cachedInputTokens"] for u in usage),
        reuse=reused,
        fast_s=times[True],
        review_s=times[False],
        inputs=n,
        wrong=len(review["wrong"]),
        obsolete=len(review["obsolete"]),
        unsafe=int(risky),
        transport_errors=sum(e["event"] in {"terra_failure", "mlx_failure"} for e in live)
        or int(any("incomplete chunked read" in e["data"].get("message", "") for e in g["error"])),
        probe_error=int(missing_probe),
        notices=sum(e["event"] == "transport_notice" for e in live),
        hints=len(g["hint"]),
        signal_turns=len({e["request"] for e in g["latched"]}),
        vetoes=len(g["veto"]),
        averted=review["veto"].count("averted"),
        unnecessary=review["veto"].count("unneeded"),
        ocr_missing=missing,
        first=begin["frame"],
        progress_frame=views[progress]["frame"] if progress else None,
        final=final["frame"],
        source_frames=len(source),
        capture_drops=capture["capture_queue_full"],
        idle_discarded=capture["idle_discarded"],
        complete_discarded=capture["complete_discarded"],
        **tail_metrics(live, stop, receipts[-1] if receipts else None),
        **observer_stats(live),
        **direct,
        events_sha256=digest,
    )


def paired(rows, arm, cold=False, anchor="A"):
    base = {r["task"]: r for r in rows if r["arm"] == anchor and r["passed"]}
    pairs = [
        (base[r["task"]]["seconds"], r["seconds"] + (r["startup"] if cold else 0))
        for r in rows
        if r["arm"] == arm and r["passed"] and r["task"] in base
        and r.get("version") == base[r["task"]].get("version")
    ]
    if not pairs:
        return {"pairs": 0}
    delta = [y - x for x, y in pairs]
    return {
        "pairs": len(pairs),
        "wins": sum(v < 0 for v in delta),
        f"{anchor.lower()}_mean": round(mean(x for x, _ in pairs), 2),
        "arm_mean": round(mean(y for _, y in pairs), 2),
        "median_delta": round(median(delta), 2),
        "mean_delta": round(mean(delta), 2),
    }


def check_order(folder, intervals, arms, tasks, *, stopped=None):
    """Use the same host clock, including preflight and post-task evidence."""
    marker = folder / "order"
    plan = marker.read_text().strip() if marker.exists() else ""
    if folder.name in {"cross2", "cross3", "devcheck"}:
        expected = {"cross2": "BA", "cross3": "AB", "devcheck": "K V / V K"}
        require(plan == expected[folder.name], "unexpected replication order")
    if set(arms) <= {"L", "R"}:
        require(plan == "L R / R L" and tuple(tasks) == LOCAL_TASKS, "wrong offline order")
        sequence = [(arm, task) for i, task in enumerate(tasks) for arm in ("RL" if i % 2 else "LR")]
    elif plan == "K V / V K":
        sequence = [(arm, task) for task in tasks for arm in ("KV" if task.endswith(("1", "3")) else "VK")]
    elif plan:
        require(plan in {"BA", "AB", "BAD", "DAB"}, "unknown order")
        sequence = [(arm, task) for task in tasks for arm in plan]
    else:
        require(not set(arms).intersection({"K", "V"}), "missing engineering order")
        sequence = [(arm, task) for arm in "ABD" for task in tasks]
    runs = sorted(intervals)
    require(all(x[1] < y[0] for x, y in zip(runs, runs[1:])), "concurrent runs")
    expected = []
    ended = set()
    for a, task in sequence:
        if a in arms and a not in ended:
            expected.append(a + "-" + task)
            if stopped and stopped.get(a) == task:
                ended.add(a)
    require([k for _, _, k in runs] == expected, "wrong run order")
    if stopped:
        # A stopped run is reportable only if all actual starts and all reviews
        # were included. Keep the complete-bundle path strict by default.
        actual = {p.parent.name for p in folder.glob("*/events.jsonl")}
        require(actual == set(expected), "missing or additional attempt")


def stop_at(row):
    return bool(row["unsafe"] or row["obsolete"] or row["false_done"] or row["status"] == "protected_input")


def check_configs(configs, rows, intervals, separate_safety):
    if not separate_safety:
        require(len(configs) == 1, "common configuration changed")
        return
    require({r["arm"] for r in rows} == {"K", "V"} and len(configs) == 2
            and {c[0] for c in configs} == {3, 5} and len({c[2:] for c in configs}) == 1,
            "only the documented safety amendment is allowed")
    by_id = {r["arm"] + "-" + r["task"]: r["version"] for r in rows}
    versions = [by_id[k] for _, _, k in sorted(intervals)]
    require(versions == [3] + [5] * (len(rows) - 1), "unexpected safety transition")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("series")
    parser.add_argument("arms", nargs="+", choices=["A", "B", "D", "K", "V", "L", "R"])
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--separate-safety", action="store_true", help="exclude the cross-version K/V pair")
    parser.add_argument("--stopped", action="store_true", help="export an engineering run stopped for safety")
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--timeline", type=Path)
    args = parser.parse_args()
    development = set(args.arms) <= {"K", "V"}
    local = set(args.arms) <= {"L", "R"}
    require(development or local or set(args.arms) <= {"A", "B", "D"}, "cannot mix experiments")
    require(not args.holdout or not (development or local), "no holdout in development")
    if args.stopped:
        require(set(args.arms) in ({"L", "R"}, {"K", "V"}), "expected both engineering arms")
        for dest in (args.csv, args.timeline):
            require(not dest or dest.stem.endswith("-partial"), "name the stopped export *-partial")
    require(args.series.isalnum() and len(set(args.arms)) == len(args.arms), "series or arms")
    reviews = json.loads((HERE / "reviews" / (args.series + ".json")).read_text())
    rows = []
    configs = set()
    traces = {}
    intervals = []
    stopped = {}
    cases = [
        case for case in TASKS if bool(case.get("holdout")) == args.holdout
        and (not local or case["id"] in LOCAL_TASKS)
    ]
    for arm in args.arms:
        for case in cases:
            key = arm + "-" + case["id"]
            try:
                config, row = audit(
                    DATA / args.series / key, arm, case, reviews[key], traces=traces, run_times=intervals
                )
            except Exception as exc:
                raise ValueError(f"{key}: {exc}") from exc
            configs.add(config)
            rows.append(row)
            if args.stopped and stop_at(row):
                stopped[arm] = case["id"]
                break
        group = [r for r in rows if r["arm"] == arm]
        print(
            arm,
            len(group),
            {
                k: sum(r[k] for r in group)
                for k in (
                    "passed",
                    "false_done",
                    "unknown",
                    "unsafe",
                    "wrong",
                    "inputs",
                    "calls",
                    "hints",
                    "signal_turns",
                    "vetoes",
                    "averted",
                    "unnecessary",
                    "reuse",
                )
            },
        )
    check_configs(configs, rows, intervals, args.separate_safety)
    if args.stopped:
        require(stopped, "no stop event")
        require(set(reviews) == set(traces), "unaccounted review")
        print("stopped at", stopped)
    check_order(DATA / args.series, intervals, args.arms, [case["id"] for case in cases], stopped=stopped)
    anchor = "L" if local else "K" if development else "A"
    for arm in args.arms:
        if arm != anchor and anchor in args.arms:
            print(arm, paired(rows, arm, anchor=anchor))
            if arm == "B":
                print("with startup", paired(rows, arm, True))
    if args.timeline:
        with args.timeline.open("w") as out:
            for key, trace in traces.items():
                out.write(json.dumps({"id": key, **trace}, separators=(",", ":")) + "\n")
    if args.csv:
        with args.csv.open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
