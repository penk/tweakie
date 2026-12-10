"""Exercise critical copper measurements through the public CLI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_eco import FIXTURE, KICAD, TWEAKIE, measured


class CriticalChecks(unittest.TestCase):
    def test_native_pass_and_missing_reference_plane(self):
        env = {**os.environ, "KICAD_PYTHON": sys.executable, "KICAD_CLI": KICAD}
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as work:
            work = Path(work).resolve()

            def invoke(expected, *args):
                result = subprocess.run([TWEAKIE, *map(str, args)], cwd=work, env=env,
                                        text=True, capture_output=True, timeout=100, check=False)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                return json.loads(result.stdout)

            baseline = invoke(0, "solve", FIXTURE / "base/monitor.kicad_sch", "--outline", FIXTURE / "outline.json",
                              "--brief", FIXTURE / "base-brief.json", "--out", work / "solve", "--timeout", "45")
            board = Path(baseline["board"])
            before = board.read_bytes()
            checks = work / "checks.json"
            paths = [
                {"name": "sense", "net": "/SENSE", "start": ["J1", "1"], "end": ["J2", "1"],
                 "layers": ["F.Cu", "B.Cu"], "max_length_mm": 30, "max_vias": 0},
                {"name": "return", "net": "/GND", "start": ["J1", "2"], "end": ["J2", "2"],
                 "layers": ["F.Cu", "B.Cu"], "max_length_mm": 30, "max_vias": 0},
            ]
            pair = {"name": "matched", "positive": "sense", "negative": "return", "max_skew_mm": 0.1}
            checks.write_text(json.dumps({"paths": paths, "pairs": [pair]}))
            passed = invoke(0, "critical", board, "--checks", checks, "--out", work / "passed")
            report = json.loads(Path(passed["critical"]["report"]).read_text())
            self.assertEqual(measured(passed), (0, 0, 0))
            self.assertAlmostEqual(report["paths"]["sense"]["planar_length_mm"], 26, places=2)
            self.assertEqual(report["pairs"][0]["status"], "complete")
            self.assertEqual(report["impedance"], "unmeasured")

            layer = {"F.Cu": "B.Cu", "B.Cu": "F.Cu"}[report["paths"]["sense"]["layers"][0]]
            paths[0]["reference_plane"] = {"layer": layer, "net": "/GND"}
            checks.write_text(json.dumps({"paths": paths, "pairs": [pair]}))
            rejected = invoke(2, "critical", board, "--checks", checks, "--out", work / "rejected")
            self.assertEqual(measured(rejected), (0, 0, 0))
            self.assertIn("adjacent filled return plane", rejected["critical"]["findings"]["sense"][0])
            report = json.loads(Path(rejected["critical"]["report"]).read_text())
            plane = report["paths"]["sense"]["reference_plane"]
            self.assertTrue(plane["adjacent_to_signal"])
            self.assertGreater(plane["samples"], 0)
            self.assertEqual(plane["samples"], plane["uncovered_samples"])

            brief_path = work / "verify-brief.json"
            brief = json.loads((FIXTURE / "base-brief.json").read_text())
            paths[0]["max_length_mm"] = 1
            brief["critical"] = {"paths": paths, "pairs": [pair]}
            brief_path.write_text(json.dumps(brief))
            verified = invoke(2, "verify", board, "--brief", brief_path, "--out", work / "verify")
            self.assertEqual(measured(verified), (0, 0, 0))
            self.assertEqual(verified["verification"]["critical"]["status"], "incomplete")
            handoff = invoke(2, "fabricate", board, "--brief", brief_path, "--out", work / "fabrication")
            self.assertEqual(measured(handoff), (0, 0, 0))
            self.assertFalse(handoff["fabrication_ready"])
            self.assertFalse((work / "fabrication" / "production").exists())
            self.assertEqual(handoff["verification"]["critical"]["status"], "incomplete")
            routed = invoke(2, "route", board, "--brief", brief_path, "--out", work / "route")
            self.assertEqual(measured(routed), (0, 0, 0))
            self.assertEqual(routed["attempts"], [])
            solved = invoke(2, "solve", FIXTURE / "base/monitor.kicad_sch", "--outline", FIXTURE / "outline.json",
                            "--brief", brief_path, "--out", work / "solve-failing", "--timeout", "45", "--attempts", "2")
            self.assertEqual(measured(solved), (0, 0, 0))
            self.assertEqual(len(solved["attempts"]), 1)
            self.assertEqual(board.read_bytes(), before)
