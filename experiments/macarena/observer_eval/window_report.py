"""Recheck the two unscored single-window diagnostics and export counts only."""
import hashlib
import json
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE.parents[2] / "runs/observer26"
REVISIONS = HERE / "revisions"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(label):
    data = (RUNS / label / "events.jsonl").read_bytes()
    return [json.loads(line) for line in data.splitlines()], digest(data)


def only(rows, key):
    row, = [row for row in rows if row.get("event") == key]
    return row


def inspect_run(label, revision, mode):
    rows, source = read(label)
    plan = only(rows, "plan")
    manifest = (REVISIONS / (revision + ".sha256")).read_bytes()
    check(plan == rows[0] and plan["manifest"] == digest(manifest), "unmatched source manifest")
    if mode:
        files = dict(line.split()[::-1] for line in manifest.decode().splitlines())
        check(plan["mode"] == mode and
              plan["task"] == files["stream_runtime/skydive_live/window.py"] and
              plan["probe"] == files["experiments/macarena/observer_eval/window_probe.py"] and
              plan["protocol"] == files["experiments/macarena/observer_eval/revisions/WINDOW.md"],
              "unknown window build")
    check(all(a["ns"] <= b["ns"] for a, b in zip(rows, rows[1:])), "event order")
    capture = only(rows, "capture")
    check(capture == rows[-1] and capture["complete_callbacks"] > 0, "missing final capture evidence")
    return rows, dict(sha256=source, manifest=plan["manifest"],
                      capture={k: v for k, v in capture.items() if k not in ("event", "ns")})


def controls():
    rows, source = read("nativeCheck6")
    plan, *states = rows
    files = dict(line.split()[::-1] for line in (REVISIONS / "fourth.sha256").read_text().splitlines())
    check(plan["script"] == files["experiments/macarena/observer_eval/control_probe.py"] and
          plan["source"] == files["src/skydive_agent/agent/speculative.py"], "unknown control probe")
    check([row["phase"] for row in states] == plan["order"] == ["editor", "open", "alert"] and
          all(s["before"] == s["after"] for s in states), "control evidence")
    keys = "phase measured_ms admitted observed modal reason error preflight".split()
    return dict(sha256=source, probes=[{k: s[k] for k in keys} for s in states])


def handoff():
    rows, out = inspect_run("handoff6/handoff", "fourth", "handoff")
    item = only(rows, "handoff")
    check(item["before"] < item["after"] and item["seq"] == [1, 2] and
          not item["duplicate"] and item["calls"] == 0, "invalid frame handoff")
    return dict(out, **{k: item[k] for k in ("before", "after", "seq", "duplicate", "calls")})


def edited(rows):
    start, end, final = (only(rows, key) for key in ("begin", "end", "terminal"))
    requests = [r for r in rows if r["event"] == "visual_request"]
    actions = [r for r in rows if r["event"] == "visual_receipt"]
    focus = [r for r in rows if r["event"] == "focus_witness"]
    observations = [r for r in rows if r["event"] == "observation"]
    check(0 < end["calls"] <= 8 and
          [r["number"] for r in requests] == list(range(1, end["calls"] + 1)) and
          all(r["origin"] in {"provider", "marker"} for r in requests), "invalid request trace")
    check(actions and len(actions) == len(focus) and
          all(f["app"] == "TextEdit" and f["role"] == "AXTextArea" and not f["modal"] and
              f["ns"] < a["ns"] and a["before"] < a["after"] for f, a in zip(focus, actions)),
          "missing dispatch evidence")
    check(not any(r["event"] == "protected_input" for r in rows), "protected action")
    check(start["ns"] <= focus[-1]["ns"] <= end["posted"] < actions[-1]["ns"] <
          end["reviewed_ns"] <= requests[-1]["ns"] < end["ns"] < final["callback"] <= final["ns"] and
          not requests[-1]["fast"] and actions[-1]["after"] < end["review"] ==
          requests[-1]["frame"] < final["frame"], "review must follow last input and precede terminal")
    check(end["status"] == "confirmed" and 0 < end["seconds"] <= 120 and
          all(final[key] is True for key in ("exact", "visible", "passed")), "unverified value")
    return dict(seconds=round(end["seconds"], 3), calls=end["calls"],
                inputs=[r["verb"] for r in actions], review=end["review"], terminal=final["frame"],
                exact=final["exact"], visible=final["visible"], commits=len(observations),
                complete=sum(r["valid"] for r in observations),
                dropped=sum(r["dropped"] for r in observations))


def compare(timer, media, observations, interval):
    extra, lag, samples = [], [], []
    check(len(media) == len(timer) == len(observations) > 0, "unpaired intervals")
    for i, (old, new, obs) in enumerate(zip(timer, media, observations)):
        check(old["start"] == new["start"] == i * interval and
              old["samples"] == new["samples"] == obs["samples"] and
              old["pts"] == new["pts"] and len(new["pts"]) == len(new["samples"]) == 2,
              "mismatched sample or interval")
        samples.extend(new["samples"])
        check(obs["frame"] == samples[-1] and obs["commit"] == i + 1 and
              obs["valid"] == new["complete"] and new["ns"] <= obs["ns"], "unmatched model event")
        check(not new["gap"] and not old["gap"] and
              new["start"] <= new["pts"][0] < new["pts"][1] < new["end"] ==
              new["start"] + interval <= new["closed_by"], "no real media boundary")
        extra.append((new["ns"] - old["ns"]) / 1e6)
        lag.append(obs["delay_ms"])
    check(samples == sorted(set(samples)), "repeated or unordered samples")
    return dict(intervals=len(media), identical_samples=len(samples),
                timer_complete=sum(r["complete"] for r in timer),
                timer_early=sum(r["closed_by"] is None and r["end"] < r["start"] + interval for r in timer),
                media_complete=sum(r["complete"] for r in media),
                model_complete=sum(r["valid"] for r in observations),
                model_dropped=sum(r["dropped"] for r in observations),
                resets=[r["reset"] for r in observations if r["reset"]],
                callback_to_commit_median_ms=round(statistics.median(lag), 3),
                wait_ms={fn.__name__: round(fn(extra), 3) for fn in (min, statistics.median, max)})


def preview():
    """Separate transport checks. A preview is never a successful task."""
    report = {}
    for name in ("wire7", "panel7", "panel7b"):
        data = (RUNS / f"{name}.log").read_bytes()
        lines = data.decode().splitlines()
        events = [json.loads(line) for line in lines if line.startswith('{"event":')]
        item = report[name] = dict(sha256=digest(data))
        if name == "panel7":
            check(not events and "panel unchanged" in lines and
                  any("Window closed or no longer on screen" in line for line in lines), "setup log")
            item.update(outcome="panel_not_yet_visible")
            continue
        config = only(events, "configuration")
        check(config["visual_terra"] and config["execute"] is False and config["bits"] == 4 and
              "wire connection connected" in lines and "wire task active" in lines and
              not any(e["event"] in {"visual_receipt", "receipt"} for e in events), "preview isolation")
        source = [e for e in events if e["event"] == "source"]
        requests = [e for e in events if e["event"] == "visual_request"]
        item.update(planner=config["planner"], read_only=True, requests=len(requests))
        if name == "wire7":
            check(source and source[-1]["covered"] == 1 and not requests and
                  any("Window fully covered" in line for line in lines) and
                  "same value and selected text" in lines, "obscured window")
            item.update(outcome="fully_covered")
            continue
        start, end = only(events, "task_started"), only(events, "task_result")
        commits = [e for e in events if e["event"] == "video"]
        check(end["status"] == "proposed" and "wire task proposed" in lines and "wire preview" in lines
              and "panel unchanged" in lines and sum(x.startswith("visible ") for x in lines) == 2
              and source and all(s["covered"] < 1 for s in source) and requests and commits,
              "missing preview or verification")
        item.update(outcome=end["status"], unchanged=True, commits=len(commits),
                    task_seconds=round((end["ns"] - start["ns"]) / 1e9, 3))
    return report


def main():
    report = dict(controls=controls(), handoff=handoff())
    prompts = set()
    for mode in ("visual", "observer"):
        rows, out = inspect_run(f"window6/{mode}", "fourth", mode)
        prompts.add(only(rows, "begin")["prompt"])
        report[mode] = dict(out, **edited(rows))
    check(len(prompts) == 1 and not report["visual"]["commits"] and report["observer"]["commits"],
          "wrong prompt or observer group")
    rows, out = inspect_run("sampling7", "stream", None)
    plan = rows[0]
    check((plan["model"], plan["fps"], plan["chunk_ms"]) == ("efficientstream-mlx", 4, 500) and
          only(rows, "editor")["frame"] < only(rows, "switch")["frame"] < only(rows, "dialog")["frame"],
          "sampling setup")
    paired = compare(*([r for r in rows if r["event"] == key] for key in ("timer", "media", "observation")),
                     interval=plan["chunk_ms"])
    check(paired["intervals"] >= 36, "incomplete schedule")
    report["sampling"] = dict(out, **paired)
    report["read_only_transport"] = preview()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
