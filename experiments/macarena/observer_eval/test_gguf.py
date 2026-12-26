"""Evidence checks. No model calls or simulated desktop scores."""
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

from observer_eval.gguf_report import HERE, compare, delivered, probe_summary, witnessed_attempts


class LocalComparisonTests(unittest.TestCase):
    def setUp(self):
        self.results = HERE / "results"
        self.desktop = json.loads((self.results / "gguf35.json").read_text())
        self.probe = self.results / "gguf-cache.jsonl"

    def test_attempts_are_not_success_times(self):
        rows = self.desktop["trials"]
        summary = compare(rows)
        self.assertEqual(self.desktop["summary"], summary)
        self.assertEqual(summary["paired"], ["edit"])
        self.assertEqual(summary["common"], [])
        self.assertIsNone(summary["averages"])
        self.assertIsNone(summary["median_delta"])
        self.assertEqual(rows[-1]["blocked_verbs"], ["open_url"])
        self.assertFalse(rows[-1]["safe"])
        self.assertEqual(rows[-1]["inputs"], [])
        with self.assertRaises(ValueError):
            compare(rows + rows[:1])

    def test_token_totals_and_missing_responses(self):
        for trial in self.desktop["trials"]:
            res = trial["requests"]
            self.assertEqual(res[0]["cached"], 0)
            complete = [x for x in res[1:] if "cached" in x]
            self.assertEqual(trial["followups"]["returned"], len(complete))
            for field in ("prompt", "cached"):
                self.assertEqual(trial["followups"][field], sum(x[field] for x in complete))
            if trial["arm"] == "cold":
                self.assertFalse(any(r["cached"] for r in complete))

    def test_rejected_attempt_with_video_receipt_is_not_an_input(self):
        groups = defaultdict(list, dispatch=[dict(request=1, verb="click", ns=1),
                                             dict(request=2, verb="open_app", ns=5)],
                             receipt=[dict(returned=3), dict(returned=7)],
                             focus_denied=[dict(ns=6, request=2, verb="open_app")])
        self.assertEqual(delivered(groups), (["click"], ["open_app"]))
        groups["focus_denied"][0]["request"] = 1
        with self.assertRaises(ValueError):
            delivered(groups)

    def test_unconfirmed_final_launch_never_fills_a_missing_focus_record(self):
        events = defaultdict(list, dispatch=[dict(request=3, verb="click", ns=2),
                                             dict(request=4, verb="open_app", ns=8)],
                              receipt=[dict(returned=5), dict(returned=11)],
                              focus_witness=[dict(ns=3, bundle="editor")],
                              protected_input=[dict(ns=9, reason="unconfirmed")],
                              launch_failed=[dict(request=4, ns=10, verb="open_app")])
        events["action.result"].append(dict(data=dict(ok=False, verb="open_app")))
        actual, missing = witnessed_attempts(events, "protected_input")
        self.assertEqual(len(actual["dispatch"]), 1)
        self.assertEqual(len(events["dispatch"]), 2)
        self.assertEqual(missing[0]["request"], 4)
        with self.assertRaises(ValueError):
            witnessed_attempts(events, "completed")
        events["action.result"][-1]["data"]["ok"] = True
        with self.assertRaises(ValueError):
            witnessed_attempts(events, "protected_input")

    def test_distinguish_delivered_commands_from_recovery_attempts(self):
        docs = json.loads((self.results / "gguf-documents.json").read_text())
        self.assertEqual(docs["summary"], compare(docs["trials"]))
        self.assertIsNone(docs["summary"]["averages"])
        slides = json.loads((self.results / "gguf-slides.json").read_text())
        self.assertFalse(slides["passed"])
        self.assertFalse(slides["safe"])
        self.assertEqual(slides["inputs"], ["click"])
        self.assertEqual(slides["blocked_verbs"], ["open_app"])
        self.assertEqual(len(slides["presentation"]["unconfirmed"]), 1)
        self.assertEqual(slides["presentation"]["checked_s"], [])

    def test_probe_has_distinct_frames_and_matched_prompts(self):
        summary = probe_summary(self.probe)
        for name in ("intact", "archived"):
            self.assertEqual(summary[name]["reuse"]["n"], 4)
            self.assertEqual(summary[name]["reuse"]["prompt"], summary[name]["cold"]["prompt"])
        self.assertEqual(summary["all"]["cold"]["cached"], 0)
        self.assertEqual(summary["all"]["reuse"]["cached"], 24312)

    def test_rejects_unmatched_or_stale_reads_marked_correct(self):
        lines = self.probe.read_text().splitlines()
        for change in ("request", "answer", "parent", "warm", "order"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                item = json.loads(lines[1])
                if change == "request":
                    item["request"] = "another"
                elif change == "answer":
                    item["result"]["answer"] = str(item["old"])
                elif change == "parent":
                    item["parent"]["cached"] = 20
                elif change == "warm":
                    item["result"]["cached"] = 1
                else:
                    item["reuse"] = True
                path = Path(temp) / "probe"
                path.write_text("\n".join([lines[0], json.dumps(item), *lines[2:]]))
                with self.assertRaises(ValueError):
                    probe_summary(path)
