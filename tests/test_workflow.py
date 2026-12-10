"""Exercise the agent interface and check the saved board with KiCad independently."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "matrix"
KICAD = (os.environ.get("KICAD_CLI") or shutil.which("kicad-cli")
         or "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")


def hashes(directory):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in directory.iterdir() if path.is_file()}


class AgentWorkflow(unittest.TestCase):
    def setUp(self):
        if sys.prefix == sys.base_prefix:
            self.fail("Use a venv created from KiCad's Python interpreter")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.source = self.work / "source"
        shutil.copytree(FIXTURE, self.source)
        self.board = self.source / "matrix.kicad_pcb"
        self.brief = self.source / "brief.json"

    def invoke(self, expected, *args):
        result = subprocess.run(
            [str(ROOT / "tweakie"), *map(str, args)], cwd=self.work,
            env={**os.environ, "KICAD_PYTHON": sys.executable, "KICAD_CLI": KICAD},
            text=True, capture_output=True, timeout=160, check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout[-3500:] + result.stderr[-1500:])
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], {0: "complete", 1: "error", 2: "incomplete"}[expected])
        return report

    def native_counts(self, board):
        drc = self.work / "independent-drc.json"
        result = subprocess.run(
            [KICAD, "pcb", "drc", "--schematic-parity", "--severity-all", "--all-track-errors",
             "--exit-code-violations", "--format", "json", "--output", str(drc), str(board)],
            text=True, capture_output=True, timeout=45, check=False,
        )
        self.assertIn(result.returncode, (0, 5), result.stderr)
        findings = json.loads(drc.read_text())
        self.assertEqual(findings["source"], board.name)
        return tuple(len(findings[k]) for k in ("violations", "unconnected_items", "schematic_parity"))

    def test_solve_from_zero_copper_with_brief_revision(self):
        import pcbnew

        original = hashes(self.source)
        parked = pcbnew.LoadBoard(str(self.board))
        self.assertEqual(len(list(parked.GetTracks())), 0)
        self.assertEqual(len(list(parked.GetFootprints())), 8)
        params = json.loads(self.brief.read_text())
        params["anchors"]["S2"] = params["anchors"]["S1"]
        conflict = self.work / "colliding-switches.json"
        conflict.write_text(json.dumps(params))
        run = self.work / "solve"
        result = self.invoke(0, "solve", self.board, "--brief", conflict, "--retry-brief",
                             self.brief, "--out", run, "--timeout", "45", "--max-passes", "12")
        self.assertEqual(result["revisions"][0]["placement"]["status"], "incomplete")
        self.assertEqual(len(result["revisions"]), 2)
        final_board = Path(result["board"])
        self.assertTrue(final_board.is_relative_to(run))
        self.assertEqual(self.native_counts(final_board), (0, 0, 0))
        verified = result["verification"]
        self.assertEqual((verified["violations"], verified["unconnected"], verified["parity"]), (0, 0, 0))
        routed = pcbnew.LoadBoard(str(final_board))
        self.assertGreater(len(list(routed.GetTracks())), 0)
        anchors = json.loads(self.brief.read_text())["anchors"]
        for footprint in routed.GetFootprints():
            ref = footprint.GetReference()
            if ref in anchors:
                pos = footprint.GetPosition()
                self.assertEqual([pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y),
                                  footprint.GetOrientationDegrees(), footprint.GetLayerName()], anchors[ref])
        self.assertEqual(hashes(self.source), original)
        saved_report = json.loads((run / "run.json").read_text())
        self.assertEqual(saved_report["board"], str(final_board))
        self.invoke(1, "solve", self.board, "--brief", self.brief, "--out", run)
        self.assertEqual(json.loads((run / "run.json").read_text()), saved_report)

        # Open one net in a copy. Every other trace and via is protected input to repair.
        repair_dir = self.work / "one-open"
        repair_dir.mkdir()
        for suffix in (".kicad_pcb", ".kicad_sch", ".kicad_pro"):
            shutil.copy2(final_board.with_suffix(suffix), repair_dir)
        repair_board = repair_dir / final_board.name
        edited = pcbnew.LoadBoard(str(repair_board))
        keep = set()
        for item in list(edited.GetTracks()):
            if item.GetNetname() == "L_COL1":
                edited.RemoveNative(item)
            else:
                keep.add(item.m_Uuid.AsString())
        self.assertTrue(keep)
        self.assertTrue(pcbnew.SaveBoard(str(repair_board), edited, True))
        self.assertEqual(self.native_counts(repair_board), (0, 1, 0))
        repaired = self.invoke(0, "route", repair_board, "--brief", self.brief,
                               "--out", self.work / "repair", "--timeout", "45")
        restored = Path(repaired["board"])
        self.assertEqual(self.native_counts(restored), (0, 0, 0))
        repaired_board = pcbnew.LoadBoard(str(restored))
        self.assertTrue(keep.issubset({t.m_Uuid.AsString() for t in repaired_board.GetTracks()}))

    def test_parked_parts_and_missing_copper_fail_separate_gates(self):
        original = hashes(self.source)
        inspection = self.invoke(2, "inspect", self.board, "--brief", self.brief)["inspection"]
        self.assertIn("courtyard_collision", {item["rule"] for item in inspection["findings"]})
        placed = self.invoke(0, "place", self.board, "--brief", self.brief, "--out", self.work / "place")
        self.assertEqual(self.native_counts(Path(placed["board"])), (0, 8, 0))
        final = self.invoke(2, "verify", placed["board"], "--brief", self.brief, "--out", self.work / "verify")
        self.assertEqual(final["verification"]["unconnected"], 8)
        envelope = {ref: {"width_mm": 35, "height_mm": 18} for ref in ("S1", "S2")}
        cap_brief = self.work / "keycaps.json"
        cap_brief.write_text(json.dumps({**json.loads(self.brief.read_text()), "keycaps": envelope}))
        collision = self.invoke(2, "inspect", placed["board"], "--brief", cap_brief)["inspection"]
        witnesses = [f for f in collision["findings"] if f["rule"] == "keycap_collision"]
        self.assertEqual(len(witnesses), 1)
        self.assertEqual(set(witnesses[0]["references"]), {"S1", "S2"})
        self.assertGreater(witnesses[0]["overlap_mm2"], 0)
        self.assertEqual(witnesses[0]["layer"], "F.Cu")
        self.assertEqual(hashes(self.source), original)

    def test_disabled_essential_rules_are_errors(self):
        path = self.board.with_suffix(".kicad_pro")
        project = json.loads(path.read_text())
        for check in ("unconnected_items", "shorting_items", "lib_footprint_mismatch"):
            with self.subTest(check=check):
                settings = project["board"]["design_settings"]["rule_severities"]
                severity = settings[check]
                settings[check] = "ignore"
                path.write_text(json.dumps(project))
                result = self.invoke(1, "verify", self.board, "--out", self.work / check)
                self.assertIn(check, result["detail"])
                settings[check] = severity

    def test_part_missing_from_board_fails_schematic_parity(self):
        import pcbnew

        loaded = pcbnew.LoadBoard(str(self.board))
        removed = next(fp for fp in loaded.GetFootprints() if fp.GetReference() == "D1")
        loaded.RemoveNative(removed)
        self.assertTrue(pcbnew.SaveBoard(str(self.board), loaded, True))
        result = self.invoke(2, "verify", self.board, "--out", self.work / "mismatch")
        self.assertGreater(result["verification"]["parity"], 0)
        native = json.loads(Path(result["verification"]["drc"]).read_text())
        self.assertIn("D1", json.dumps(native["schematic_parity"]))


if __name__ == "__main__":
    unittest.main()
