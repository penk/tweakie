"""Run an additive service-header ECO through the public tweakie interface."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(os.environ.get("TWEAKIE_ECO_FIXTURE") or ROOT / "tests" / "fixtures" / "eco")
KICAD = (os.environ.get("KICAD_CLI") or shutil.which("kicad-cli")
         or "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")
TWEAKIE = os.environ.get("TWEAKIE_TEST_BINARY") or str(ROOT / "tweakie")
EVIDENCE = os.environ.get("TWEAKIE_ECO_EVIDENCE")


def snapshot(board_path):
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    copper = {}
    for item in board.GetTracks():
        via = isinstance(item, pcbnew.PCB_VIA)
        data = {"net": item.GetNetname(), "width": item.GetWidth(), "lock": item.IsLocked()}
        if via:
            data.update(kind="via", at=list(item.GetPosition()), through_type=item.GetViaType(),
                        drill=item.GetDrillValue(), span=[item.TopLayer(), item.BottomLayer()])
        else:
            data.update(kind="segment", start=list(item.GetStart()), end=list(item.GetEnd()),
                        layer=item.GetLayerName())
        copper[item.m_Uuid.AsString()] = data
    footprints = {
        fp.GetReference(): {
            "uuid": fp.m_Uuid.AsString(), "position": list(fp.GetPosition()),
            "angle": fp.GetOrientationDegrees(), "layer": fp.GetLayerName(),
            "library": fp.GetFPIDAsString(), "path": fp.GetPath().AsString(),
            "lock": fp.IsLocked(),
            "pads": sorted((p.GetNumber(), p.GetNetname(), tuple(p.GetPosition())) for p in fp.Pads()),
        }
        for fp in board.GetFootprints()
    }
    return copper, footprints


def measured(result):
    return tuple(result["verification"][key] for key in ("violations", "unconnected", "parity"))


class AdditiveEco(unittest.TestCase):
    def invoke(self, expected, *args):
        env = {**os.environ, "KICAD_PYTHON": sys.executable, "KICAD_CLI": KICAD}
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [TWEAKIE, *map(str, args)], cwd=self.work, env=env, text=True,
            capture_output=True, timeout=160, check=False,
        )
        expected_codes = expected if isinstance(expected, tuple) else (expected,)
        self.assertIn(result.returncode, expected_codes, result.stdout[-3500:] + result.stderr[-1500:])
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], {0: "complete", 1: "error", 2: "incomplete"}[result.returncode])
        return report

    def run_service_header(self, name, *, seed_vias):
        if EVIDENCE:
            self.work = (Path(EVIDENCE) / name).resolve()
            self.work.mkdir(parents=True)
        else:
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            self.work = Path(temp.name).resolve()
        inputs = self.work / "inputs"
        shutil.copytree(FIXTURE, inputs)
        if seed_vias:
            through_hole = 'PinHeader_1x02_P2.54mm_Vertical"'
            smd = 'PinHeader_1x02_P2.54mm_Vertical_SMD_Pin1Right"'
            for schematic in inputs.glob("*/monitor.kicad_sch"):
                schematic.write_text(schematic.read_text().replace(through_hole, smd, 2))
            brief_path = inputs / "base-brief.json"
            brief = json.loads(brief_path.read_text())
            brief["anchors"]["J2"][3] = "B.Cu"
            brief_path.write_text(json.dumps(brief, indent=2) + "\n")

        before = {p.relative_to(inputs): p.read_bytes() for p in inputs.rglob("*") if p.is_file()}
        baseline = self.invoke(0, "solve", inputs / "base/monitor.kicad_sch",
                               "--outline", inputs / "outline.json", "--brief", inputs / "base-brief.json",
                               "--out", self.work / "baseline", "--timeout", "45")
        self.assertEqual(measured(baseline), (0, 0, 0))
        old_board = Path(baseline["board"])
        old_members = {old_board.with_suffix(ext): old_board.with_suffix(ext).read_bytes()
                       for ext in (".kicad_pcb", ".kicad_pro", ".kicad_sch")}
        old_copper, old_poses = snapshot(old_board)
        self.assertTrue(old_copper)
        self.assertEqual(set(old_poses), {"J1", "J2"})
        self.assertEqual(any(item["kind"] == "via" for item in old_copper.values()), seed_vias)

        brief_path = inputs / "service-header-brief.json"
        added = self.invoke(2, "eco", old_board, inputs / "added-service-header/monitor.kicad_sch",
                            "--brief", brief_path, "--out", self.work / "eco")
        self.assertTrue(added["ready_to_route"], Path(added["run_report"]).read_text())
        self.assertEqual(measured(added), (0, 2, 0))
        staged_copper, staged_poses = snapshot(added["board"])
        self.assertEqual(staged_copper, old_copper)
        self.assertEqual({ref: staged_poses[ref] for ref in old_poses}, old_poses)
        self.assertEqual(set(staged_poses) - old_poses.keys(), {"J3"})
        self.assertEqual([p[1] for p in staged_poses["J3"]["pads"]], ["/SENSE", "/GND"])

        routed = self.invoke(0, "route", added["board"], "--out", self.work / "routed",
                             "--brief", brief_path, "--timeout", "45", "--attempts", "2")
        confirmed = self.invoke(0, "verify", routed["board"], "--out", self.work / "verified",
                                "--brief", brief_path)
        self.assertEqual(measured(confirmed), (0, 0, 0))
        final_copper, final_poses = snapshot(confirmed["board"])
        self.assertEqual(final_poses, staged_poses)
        retained = {uid: final_copper[uid] for uid in old_copper}
        self.assertEqual(retained, old_copper)
        new_items = {uid: final_copper[uid] for uid in final_copper.keys() - old_copper.keys()}
        self.assertEqual({item["net"] for item in new_items.values()}, {"/GND", "/SENSE"})
        self.assertEqual([*final_poses["J3"]["position"], final_poses["J3"]["angle"], final_poses["J3"]["layer"]],
                         [28000000, 35000000, 0, "F.Cu"])
        reports = {"baseline": baseline, "eco": added, "route": routed, "verify": confirmed}

        if not seed_vias:
            blocked = self.invoke((1, 2), "eco", old_board, inputs / "added-service-header/monitor.kicad_sch",
                                  "--brief", inputs / "overlap-brief.json", "--out", self.work / "overlap")
            self.assertFalse(blocked.get("ready_to_route"))
            self.assertNotEqual(blocked["status"], "complete")
            self.assertNotIn("board", blocked)
            split = self.invoke(1, "eco", old_board, inputs / "split-existing-net/monitor.kicad_sch",
                                "--brief", inputs / "service-header-brief.json", "--out", self.work / "split")
            self.assertFalse(split.get("ready_to_route"))
            self.assertNotIn("board", split)
            self.assertIn("J2.1", split["detail"])
            self.assertIn("RETURN_SENSE", split["detail"])
            reports.update(overlap=blocked, split=split)
        self.assertEqual({path: path.read_bytes() for path in old_members}, old_members)
        self.assertEqual({p.relative_to(inputs): p.read_bytes() for p in inputs.rglob("*")
                          if p.is_file()}, before)
        if EVIDENCE:
            evidence = {
                "entrypoint": TWEAKIE, "kicad_cli": KICAD, "reports": reports,
                "original_copper": old_copper, "eco_copper": staged_copper,
                "retained_final_copper": retained, "added_copper": new_items,
                "count_by_kind": {"original": Counter(item["kind"] for item in old_copper.values()),
                                  "final": Counter(item["kind"] for item in final_copper.values())},
                "original_poses": old_poses, "final_poses": final_poses,
                "source_project_sha256": {str(path): hashlib.sha256(data).hexdigest()
                                          for path, data in old_members.items()},
                "fixture_sha256": {str(path): hashlib.sha256(data).hexdigest()
                                    for path, data in before.items()},
            }
            (self.work / "acceptance.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")

    def test_service_header_route_preserves_original_copper_and_poses(self):
        self.run_service_header("service-header", seed_vias=False)

    def test_service_header_preserves_original_through_vias(self):
        self.run_service_header("service-header-with-vias", seed_vias=True)


if __name__ == "__main__":
    unittest.main()
