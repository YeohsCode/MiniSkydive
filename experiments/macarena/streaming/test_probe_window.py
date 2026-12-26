"""Scheduling replays use only evidence already available in that episode."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_window import opportunities


def samples(costs):
    rows = []

    def add(kind, ms, **kw):
        rows.append(dict(event=kind, ns=ms * 1_000_000, **kw))

    for i, cost in enumerate(costs):
        n = i * 2 + 1
        t = n * 1500
        add("request", t, number=n)
        add("receipt", t + 10, frame=n, after=n + 1)
        add("action.result", t + 11, data=dict(verb="move", ok=True, simulated=False))
        add("candidate_registered", t + 20, candidate_id=str(n), request=n)
        add("request", t + 120, number=n + 1)
        add("state_probe", t + 120 + cost, candidate_id=str(n), request=n + 1,
            probe_ms=cost, modal_visible=False)
    return rows


class ProbeReplayTests(unittest.TestCase):
    def test_cold_start_and_no_lookahead(self):
        for future in (16, 600):
            rows = list(opportunities(samples([48, 75, 60, future])))
            self.assertEqual([r["decision"] for r in rows], ["observe"] * 3 + ["prepare"])
            self.assertEqual(rows[-1]["gap_ms"], 100)
            self.assertEqual(rows[-1]["fits"], int(future <= 100))
            self.assertEqual(rows[-1]["overlap_ceiling_ms"], min(future, 100))
        self.assertEqual(list(opportunities(samples([120, 110, 180, 1])))[-1]["decision"],
                         "insufficient_time")

    def test_registration_before_parent_cannot_claim_extra_overlap(self):
        rows = samples([150])
        rows[2]["ns"] = 70_000_000 + rows[0]["ns"]
        rows[2], rows[3] = rows[3], rows[2]
        self.assertEqual(list(opportunities(rows))[0]["overlap_ceiling_ms"], 50)
        rows[1]["after"] = rows[1]["frame"]
        outcome, = opportunities(rows)
        self.assertEqual(outcome["decision"], "no_parent_evidence")
        self.assertEqual(outcome["overlap_ceiling_ms"], 0)
