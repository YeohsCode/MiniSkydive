"""Counter and evidence invariants. These synthetic records are never scored."""

import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

from observer_eval.audit import (
    NS,
    check_configs,
    check_direct_reviews,
    check_local,
    check_order,
    check_signals,
    check_task,
    intervals,
    observer_stats,
    paired,
    repeated_inputs,
    timeline,
)


class AuditTests(unittest.TestCase):
    def test_safety_exception_does_not_accept_other_config_changes(self):
        rows = [dict(arm=a, task=str(i), version=v) for i, (a, v) in enumerate(zip("KVV", [3, 5, 5]))]
        times = [(i, i, r["arm"] + "-" + r["task"]) for i, r in enumerate(rows)]
        configs = {(3, "original", "same"), (5, "safe", "same")}
        check_configs(configs, rows, times, True)
        with self.assertRaises(ValueError):
            check_configs(configs, rows, times, False)
        with self.assertRaises(ValueError):
            check_configs({(3, "orig", "a"), (5, "safe", "b")}, rows, times, True)
        with self.assertRaises(ValueError):
            check_configs(configs, rows, [(-t, -t, k) for t, _, k in times], True)

    def test_must_include_each_arm_up_to_its_own_stop_and_no_resubmissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "order").write_text("L R / R L")
            runs = []
            for i, key in enumerate(("L-N1", "R-N1", "R-W1", "L-W1", "L-X1")):
                (folder / key).mkdir()
                (folder / key / "events.jsonl").touch()
                runs.append((2 * i, 2 * i + 1, key))
            opts = ("LR", ("N1", "W1", "X1"))
            stop = {"R": "W1"}
            check_order(folder, runs, *opts, stopped=stop)
            with self.assertRaises(ValueError):
                check_order(folder, runs, *opts)
            with self.assertRaises(ValueError):
                check_order(folder, runs[:3] + runs[4:], *opts, stopped=stop)
            (folder / "R-X1").mkdir()
            (folder / "R-X1/events.jsonl").touch()
            with self.assertRaisesRegex(ValueError, "additional attempt"):
                check_order(folder, runs, *opts, stopped=stop)

    def test_unchanged_evidence_is_separate_from_completion_and_error(self):
        def click(x, ratio=0):
            return [
                {"event": "action.emit", "data": {"verb": "click", "args": {"x": x, "y": 17}}},
                {"event": "dispatch", "verb": "click"},
                {"event": "receipt", "change": ratio},
            ]

        events = click(2) * 3 + click(2, .02) + click(2) * 2 + click(1) * 2
        self.assertEqual(repeated_inputs(events), {"zero_change": 7, "longest_same_input_without_change": 3})
        with self.assertRaises(ValueError):
            repeated_inputs(click(3)[1:])

    def test_offline_experiments_are_separate_and_l_cannot_have_hits(self):
        model = "qwen3-vl-4b-instruct-4bit"
        cfg = dict(version=4, upstream=None, model=model, cli=None, effort="greedy")
        g = defaultdict(list, local_engine=[dict(startup=1, temperature=0, max_kv_tokens=0, recent_images=4)])
        g["request"] = [dict(number=1, images=1, ns=0)]
        g["mlx_start"] = [dict(request=1, model=model, images=1)]
        hits = dict(cached_tokens=0)
        g["mlx_output"] = [dict(request=1, ns=5, usage=dict(prompt_tokens=34, prompt_tokens_details=hits))]
        args = g, cfg, dict(startup=1), "L", dict(id="N1")
        check_local(*args)
        hits["cached_tokens"] = 3
        with self.assertRaisesRegex(ValueError, "cache hit"):
            check_local(*args)
        hits["cached_tokens"] = 0
        g["terra_start"] = [dict(model=model)]
        with self.assertRaisesRegex(ValueError, "offline"):
            check_local(*args)

    def test_evicted_chunks_have_no_model_latency(self):
        evicted = {"event": "commit", "commit": None, "dropped": 2, "sealed_ns": None, "callback_ns": None}
        completed = {
            "event": "commit",
            "commit": 3,
            "frames": [1, 2],
            "callback_ns": NS,
            "ns": 2 * NS,
            "sealed_ns": NS + 400_000_000,
            "page_refresh": True,
            "dropped": None,
            "reset": None,
        }
        r = observer_stats([evicted, completed])
        self.assertEqual((r["commits"], r["processed"], r["dropped"]), (1, 2, 2))
        self.assertEqual((r["seal_ms"], r["arrival_ms"]), (400, 1000))
        self.assertIsNone(observer_stats([evicted])["arrival_ms"])

    def test_request_overlap_and_cutoff(self):
        events = [
            {"event": "request", "ns": NS, "fast": True},
            {"event": "request", "ns": 2 * NS, "fast": False},
            {"event": "terra_output", "ns": 4 * NS},
            {"event": "request", "ns": 5 * NS, "fast": True},
            {"event": "end", "ns": 6 * NS},
            {"event": "terra_output", "ns": 8 * NS},
        ]
        self.assertEqual(intervals(events, 6 * NS), {True: 2, False: 2})

    def test_no_credit_for_a_wrong_file_or_a_dialog_click(self):
        review = {"outcome": "met", "link": 1}
        evidence = {"final": {"lines": ["visible"]}}
        screen = {"saved": "other", "app": "TextEdit", "title": "Brief.rtf"}
        groups = {"dispatch": [{"verb": "click"}], "focus_witness": [{"app": "osascript"}]}
        with self.assertRaisesRegex(ValueError, "application disagrees"):
            check_task(
                {"app": "TextEdit", "saved": "visible", "visible": ["visible"]},
                screen,
                evidence,
                review,
                groups,
            )
        with self.assertRaisesRegex(ValueError, "Safari"):
            check_task(
                {"id": "W2", "app": "Safari", "visible": ["visible"]},
                {"app": "Safari"},
                evidence,
                review,
                groups,
            )

    def test_signal_needs_a_live_source_and_no_later_input(self):
        g = defaultdict(list)
        g["request"] = [{"number": 1, "frame": 10}]
        g["commit"] = [
            {
                "commit": 1,
                "frame": 20,
                "ns": NS * 2 + 500,
                "page_refresh": True,
                "complete": True,
                "generation": 1,
                "window": 9,
                "callback_ns": 2 * NS,
                "reset": None,
                "dropped": None,
            }
        ]
        g["latched"] = [
            {
                "event": "latched",
                "request": 1,
                "commit": 1,
                "frame": 20,
                "current": 20,
                "basis": 10,
                "ns": NS * 2 + 900,
                "source_ratio": 0.05,
                "ratio": 0.05,
            }
        ]
        g["veto"] = [
            {
                "event": "veto",
                "request": 1,
                "commit": 1,
                "source": 20,
                "current": 40,
                "basis": 10,
                "ns": NS * 9 + 300,
                "ratio": 0.04,
            }
        ]
        observer = {"window": 9}
        frames = {10: NS, 20: 2 * NS, 40: 9 * NS}
        check_signals(g, observer, frames)
        with self.assertRaisesRegex(ValueError, "stale current"):
            check_signals(g, observer, {**frames, 40: NS * 8})
        g["dispatch"] = [{"request": 1, "ns": NS * 10}]
        with self.assertRaisesRegex(ValueError, "dispatched"):
            check_signals(g, observer, frames)

    def test_paired_keeps_only_common_success(self):
        rows = [
            {"arm": "A", "task": "a", "passed": 1, "seconds": 40},
            {"arm": "A", "task": "b", "passed": 0, "seconds": 1},
            {"arm": "B", "task": "a", "passed": 1, "seconds": 38, "startup": 3},
            {"arm": "B", "task": "b", "passed": 1, "seconds": 20, "startup": 2},
        ]
        self.assertEqual(paired(rows, "B")["pairs"], 1)
        self.assertEqual(paired(rows, "B")["wins"], 1)
        self.assertEqual(paired(rows, "B", True)["wins"], 0)

    def test_direct_review_requires_fresh_evidence_after_dispatch_and_actual_review(self):
        events = {
            "request": [
                {"number": 1, "ns": 2, "fast": True},
                {"number": 2, "ns": 50, "fast": False, "frame": 27},
            ],
            "dispatch": [{"request": 1}],
            "receipt": [{"ns": 20}],
            "direct_review": [{"request": 1, "ns": 40, "blocked": False}],
        }
        self.assertEqual(check_direct_reviews(events, {27: 30})["direct_last"], 1)
        for stale in [20, 41]:
            with self.assertRaisesRegex(ValueError, "post-input"):
                check_direct_reviews(events, {27: stale})
        events["request"][1]["fast"] = True
        with self.assertRaisesRegex(ValueError, "review not next"):
            check_direct_reviews(events, {27: 30})
        events["direct_review"][0]["blocked"] = True
        self.assertEqual(check_direct_reviews(events, {27: 30})["direct_last"], 0)

    def test_export_omits_answers_and_document_text(self):
        rows = [
            {"ns": 0, "event": "begin"},
            {"ns": NS, "event": "dispatch", "args": "private"},
            {"ns": 2 * NS, "event": "terra_output", "answer": "private"},
            {"ns": 3 * NS, "event": "end"},
            {"ns": 4 * NS, "event": "state", "saved": "private"},
        ]
        exported = timeline(0, rows, {"sha256": "digest"})
        self.assertNotIn("private", str(exported))
        self.assertEqual(len(exported["events"]), 3)

    def test_direct_verdict_exports_no_plan(self):
        decision = {"task_completed": False, "should_continue": True, "next_action_plan": "private"}
        rows = [
            {"ns": 0, "event": "begin"},
            {"ns": NS, "event": "direct_review", "request": 3, "blocked": False},
            {"ns": 2 * NS, "event": "request", "number": 4, "fast": False},
            {"ns": 3 * NS, "event": "reflection.json", "data": {"decision": decision}},
            {"ns": 4 * NS, "event": "end"},
        ]
        result = timeline(0, rows, {"sha256": "digest"})["events"]
        self.assertIn([3000, "direct_verdict", 4, False, True], result)
        self.assertNotIn("private", str(result))


if __name__ == "__main__":
    unittest.main()
