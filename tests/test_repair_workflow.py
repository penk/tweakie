"""Verify the public selective repair and replacement ECO workflow on service headers."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import test_eco
from tweakie.project import project_hashes


FIXTURE = Path(os.environ.get("TWEAKIE_REPAIR_FIXTURE") or
               Path(__file__).parent / "fixtures" / "repair").resolve()
EVIDENCE = os.environ.get("TWEAKIE_REPAIR_EVIDENCE")
measured = test_eco.measured
snapshot = test_eco.snapshot


class SelectiveRepair(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        if EVIDENCE:
            self.work = Path(EVIDENCE).resolve() / self._testMethodName
            self.work.mkdir(parents=True)
        else:
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.work = Path(directory.name).resolve()
        self.board = FIXTURE / "original/monitor.kicad_pcb"
        self.edited = FIXTURE / "edited/monitor.kicad_sch"
        self.brief = FIXTURE / "brief.json"
        self.changes = FIXTURE / "changes.json"
        self.old_hashes = project_hashes(self.board)
        self.edited_hashes = project_hashes(self.edited)
        self.before_copper, self.before_footprints = snapshot(self.board)
        self.assertTrue(self.before_footprints["J1"]["lock"])

    def tearDown(self):
        self.assertEqual(self.old_hashes, project_hashes(self.board))
        self.assertEqual(self.edited_hashes, project_hashes(self.edited))

    def _route(self, staged):
        routed = self.invoke(0, "route", staged["board"], "--brief", self.brief, "--attempts", "2",
                             "--timeout", "30", "--out", self.work / "route")
        self.assertEqual(measured(routed), (0, 0, 0))
        verified = self.invoke(0, "verify", routed["board"], "--brief", self.brief, "--out", self.work / "verify")
        self.assertEqual(measured(verified), (0, 0, 0))
        return snapshot(verified["board"])

    def test_selective_uuid_ripup_preserves_unrelated_copper_and_routes(self):
        selected, = json.loads(self.changes.read_text())["ripup_uuids"]
        staged = self.invoke(2, "ripup", self.board, "--uuid", selected, "--brief", self.brief,
                             "--out", self.work / "ripup")
        self.assertTrue(staged["ready_to_route"])
        self.assertEqual(measured(staged), (0, 1, 0))
        receipt = json.loads(Path(staged["ripup"]).read_text())
        self.assertEqual(set(receipt["removed_copper"]), {selected})
        kept = set(self.before_copper) - {selected}
        self.assertEqual(set(receipt["retained_copper_uuids"]), kept)
        copper, footprints = self._route(staged)
        self.assertEqual({uid: copper[uid] for uid in kept}, {uid: self.before_copper[uid] for uid in kept})
        self.assertEqual(footprints, self.before_footprints)
        refused = self.invoke(1, "ripup", self.board, "--net", "/GND", "--out", self.work / "locked")
        self.assertIn("locked routed copper", refused["detail"])
        self.assertFalse((self.work / "locked/project").exists())

    def test_component_replacement_and_declared_pin_rebind_routes(self):
        staged = self.invoke(2, "eco", self.board, self.edited, "--brief", self.brief,
                             "--changes", self.changes, "--out", self.work / "eco")
        self.assertTrue(staged["ready_to_route"])
        self.assertEqual(measured(staged), (0, 2, 0))
        report = json.loads(Path(staged["eco"]).read_text())
        self.assertEqual(report["replaced_references"], ["J2"])
        self.assertEqual(report["added_nets"], ["/RETURN_SENSE"])
        self.assertEqual(len(report["rebound_pad_uuids"]), 1)
        kept = set(self.before_copper) - report["removed_copper"].keys()
        self.assertTrue(kept)
        self.assertTrue(all(self.before_copper[uid]["lock"] for uid in kept))
        copper, footprints = self._route(staged)
        self.assertEqual({uid: copper[uid] for uid in kept}, {uid: self.before_copper[uid] for uid in kept})
        self.assertEqual(footprints["J1"], self.before_footprints["J1"])
        self.assertNotEqual(footprints["J2"]["uuid"], self.before_footprints["J2"]["uuid"])
        self.assertNotEqual(footprints["J2"]["path"], self.before_footprints["J2"]["path"])
        self.assertTrue(footprints["J2"]["library"].endswith("_Horizontal"))
        self.assertEqual(footprints["J3"]["uuid"], self.before_footprints["J3"]["uuid"])
        self.assertEqual(footprints["J3"]["pads"][0][1], "/RETURN_SENSE")
        undeclared = json.loads(self.changes.read_text())
        del undeclared["rebind"]
        scope = self.work / "undeclared.json"
        scope.write_text(json.dumps(undeclared))
        refused = self.invoke(1, "eco", self.board, self.edited, "--brief", self.brief,
                              "--changes", scope, "--out", self.work / "undeclared")
        self.assertIn("retained pin J3.1", refused["detail"])
        self.assertFalse((self.work / "undeclared/project").exists())
