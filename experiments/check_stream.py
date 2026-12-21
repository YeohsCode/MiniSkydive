"""Validate the archived sessions and local transport invariants, without inference."""

import asyncio
import json
import unittest
from pathlib import Path

from helljumper.harness.codex_stdio import require_text_input
from helljumper.models.weights import MANIFEST
from helljumper.platforms.macos.visibility import covered_fraction
from helljumper.streaming.state import box_confirms, parse_location

from skydive_agent.stream_session import parse_args, pcm_blocks

ROOT = Path(__file__).parent / "results"


def rows(name):
    return [
        json.loads(line) for line in (ROOT / f"{name}.jsonl").read_text().splitlines()
    ]


class StreamTests(unittest.TestCase):
    def test_geometry(self):
        rect = (0, 0, 100, 100)
        self.assertEqual(covered_fraction(rect, []), 0)
        self.assertEqual(covered_fraction(rect, [(-10, 0, 60, 100)] * 2), 0.5)
        self.assertEqual(covered_fraction(rect, [(0, 0, 75, 100), (50, 0, 50, 100)]), 1)
        self.assertEqual(
            covered_fraction(rect, [(0, 0, 50, 50), (50, 50, 50, 50)]), 0.5
        )

    def test_point_inside_labelled_bounds(self):
        point = parse_location('{"found":true,"evidence":"X","x":81,"y":14}')
        self.assertTrue(box_confirms(point, '{"label":"X","box":[61,1,95,55]}'))
        for bad in (
            "[81,14]",
            '{"label":"Y","box":[61,1,95,55]}',
            '{"label":"X","box":[61,1,79,55]}',
            '{"label":"X","box":[0,0,1000,1000]}',
            '{"label":"X","box":[true,1,95,55]}',
        ):
            self.assertFalse(box_confirms(point, bad))

    def test_archive(self):
        for name in (
            "locations-mini",
            "restrictions-mini",
            "locations-hj",
            "restrictions-hj",
        ):
            records = rows(name)
            self.assertEqual(records[0]["checkpoint"], MANIFEST["efficientstream-mlx"])
            plans = [r for r in records if r["event"] == "state_plan"]
            self.assertEqual(len(plans), 3)
            self.assertFalse(
                any(r["event"] in {"proposal", "receipt", "action"} for r in records)
            )
            for r in records:
                if r["event"] == "state_query" and r["status"] == "available":
                    self.assertGreater(r["commit"], 0)
                    self.assertEqual(r["additional_vision_calls"], 0)
                if r["event"] == "turn_started":
                    self.assertEqual(r["reported_model"], "gpt-6.1-terra")
                    self.assertEqual(r["input_types"], ["text"])
            for p in plans:
                self.assertTrue(
                    any(
                        r.get("commit") and r["frame"] == p["frame"] and "frames" in r
                        for r in records
                    )
                )
            self.assertTrue(
                any(
                    r["event"] == "locate" and r["status"] == "unavailable"
                    for r in records
                )
            )

    def test_voice_interrupt(self):
        records = rows("interrupt")
        old, new = [r for r in records if r["event"] == "turn_started"]
        onset, final = [
            r for r in records if r["event"] == "voice" and r["kind"] != "partial"
        ]
        (cancel,) = [r for r in records if r["event"] == "cancelled"]
        self.assertTrue(
            old["ns"] < onset["ns"] < cancel["ns"] < final["ns"] < new["ns"]
        )
        self.assertEqual(
            [p["task"] for p in records if p["event"] == "state_plan"], [new["task"]]
        )
        self.assertTrue(
            any(
                r["event"] == "video"
                and r["commit"]
                and onset["ns"] < r["ns"] < final["ns"]
                for r in records
            )
        )
        self.assertTrue(final["text"])
        self.assertEqual(records[-1]["status"], "planned")

    def test_pcm_boundaries(self):
        async def read():
            q = asyncio.Queue()
            pcm = bytes(range(256)) * 8
            for chunk in (pcm[:400], pcm[400:1466], pcm[1466:]):
                await q.put(chunk)
            blocks = pcm_blocks(q)
            self.assertEqual(await anext(blocks), pcm[:1024])
            self.assertEqual(await anext(blocks), pcm[1024:])
            await blocks.aclose()

        asyncio.run(read())

    def test_adapter_boundary(self):
        require_text_input([{"type": "text", "text": "status"}])
        with self.assertRaises(ValueError):
            require_text_input([{"type": "image", "url": "x"}])
        args = parse_args(["--client", "app", "--window", "12"])
        self.assertFalse(args.execute)


if __name__ == "__main__":
    unittest.main()
