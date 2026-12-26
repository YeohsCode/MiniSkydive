"""Evidence checks. No model calls or simulated desktop scores."""
import json
import tempfile
import unittest
from pathlib import Path

from observer_eval.gguf_report import HERE, compare, probe_summary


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
