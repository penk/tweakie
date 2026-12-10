"""Exercise additive identity, library and retained-object checks."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tweakie.eco import _changes, _pin_map, _preserved_digest
from tweakie.population import Component, Pin, _footprint_sources
from tweakie.project import project_hashes


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "eco"
KICAD = (os.environ.get("KICAD_CLI") or shutil.which("kicad-cli")
         or "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")


class EcoRules(unittest.TestCase):
    def test_retained_identity_and_pin_assignments_cannot_change(self):
        first = Component("X:part", "first", "/e1bbe307-bf4e-54f0-9f81-49b2834adba5", {}, {})
        second = replace(first, path="/7df92b3c-46de-5689-b2e6-3682f0d9dcc6")
        pin = Pin("J1", "1", "", "passive")
        new_pin = replace(pin, reference="J2")
        baseline = {"J1": first}
        old_pins = _pin_map({"before": (pin,)})
        extended = _pin_map({"before": (pin, new_pin)})
        self.assertEqual(_changes(baseline, old_pins, {"J1": first, "J2": second}, extended), ["J2"])
        with self.assertRaisesRegex(ValueError, "cannot rename retained reference J1 to J4"):
            _changes(baseline, old_pins, {"J4": first}, extended)
        with self.assertRaisesRegex(ValueError, "cannot replace the schematic instance UUID for J1"):
            _changes(baseline, old_pins, {"J1": second}, extended)
        with self.assertRaisesRegex(ValueError, "retained pin J1.1 from 'before' to 'repartitioned'"):
            _changes(baseline, old_pins, {"J1": first, "J2": second},
                     _pin_map({"repartitioned": (pin,), "before": (new_pin,)}))

    def test_board_identity_includes_copper_net_geometry_and_retained_fields(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "board.kicad_pcb"
            old = ('(kicad_pcb (net 0 "") (net 1 "old")'
                   ' (footprint "X:old" (property "Text" "(net 1)"))'
                   ' (segment (start 10 20) (end 30 40) (net 1))'
                   ' (zone (net 0) (fill yes (thermal_gap 0.4)) (filled_polygon (xy 0 0)))'
                   ' (zone (net 1) (fill yes (thermal_gap 0.5)) (filled_polygon (xy 1 1))))')
            path.write_text(old)
            original = _preserved_digest(path)
            added = ('(footprint "X:new" (uuid "546e68a5-62c7-4e56-8184-e4c46bdddf68")) '
                     '(net 1 "new") (net 2 "old")')
            new = (old.replace('(net 1 "old")', added).replace('(end 30 40) (net 1)', '(end 30 40) (net 2)')
                   .replace('(zone (net 1)', '(zone (net 2)').replace('(xy 0 0)', '(xy 3 3)'))
            skip = ({"546e68a5-62c7-4e56-8184-e4c46bdddf68"}, {"new"})
            path.write_text(new)
            self.assertEqual(_preserved_digest(path, *skip), original)
            for after in (new.replace('(end 30 40)', '(end 30 41)'),
                          new.replace('(end 30 40) (net 2)', '(end 30 40) (net 1)'),
                          new.replace('"Text" "(net 1)"', '"Text" "(net 2)"'),
                          new.replace('(xy 1 1)', '(xy 3 3)')):
                path.write_text(after)
                self.assertNotEqual(_preserved_digest(path, *skip), original)

    def test_native_eco_keeps_partial_copper_and_supports_additive_local_library(self):
        import pcbnew as pcb

        if sys.prefix == sys.base_prefix:
            self.fail("Use a virtual environment using KiCad's matching Python")
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()

            def invoke(expected, *args):
                result = subprocess.run(
                    [str(ROOT / "tweakie"), *map(str, args)], cwd=work,
                    env={**os.environ, "KICAD_PYTHON": sys.executable, "KICAD_CLI": KICAD},
                    capture_output=True, text=True, timeout=90, check=False,
                )
                self.assertEqual(result.returncode, expected, result.stdout[-3000:] + result.stderr[-1500:])
                return json.loads(result.stdout)

            baseline, edited = work / "base", work / "edited"
            shutil.copytree(FIXTURE / "base", baseline)
            shutil.copytree(FIXTURE / "added-service-header", edited)
            original_id = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
            item = original_id.split(":")[1]
            source = _footprint_sources({"J3": Component(original_id, "", "", {}, {})},
                                        baseline, Path(KICAD), pcb)[original_id]

            def row(alias, path):
                return f'(lib (name "{alias}") (type "KiCad") (uri "${{KIPRJMOD}}/{path}") (options "") (descr ""))'

            baseline_row = row("ExistingFixture", "stock.pretty")
            for root in (baseline, edited):
                stock = root / "stock.pretty"
                stock.mkdir()
                shutil.copyfile(source, stock / source.name)
                (root / "fp-lib-table").write_text(f"(fp_lib_table (version 7) {baseline_row})\n")
            (edited / "stock.pretty" / "Added.kicad_mod").write_bytes(source.read_bytes())
            local = edited / "service.pretty"
            local.mkdir()
            shutil.copyfile(source, local / source.name)
            (edited / "fp-lib-table").write_text(
                f"(fp_lib_table (version 7) {baseline_row} {row('Service', 'service.pretty')})\n"
            )
            schematic = edited / "monitor.kicad_sch"
            schematic.write_text(schematic.read_text().replace(
                f'"{original_id}" (at 66.04 76.20', f'"Service:{item}" (at 66.04 76.20', 1).replace(
                '(label "GND" (at 50.80 78.74', '(label "ADDED_NET" (at 50.80 78.74', 1))

            populated = invoke(0, "populate", baseline / "monitor.kicad_sch",
                               "--outline", FIXTURE / "outline.json", "--out", work / "population")
            placed = invoke(0, "place", populated["board"], "--brief", FIXTURE / "base-brief.json",
                            "--out", work / "place")
            board = Path(placed["board"])
            loaded = pcb.LoadBoard(str(board))
            sense = loaded.FindNet("/SENSE")
            pads = [pad for fp in loaded.GetFootprints() for pad in fp.Pads()
                    if pad.GetNetname() == "/SENSE"]
            copper = pcb.PCB_TRACK(loaded)
            copper.SetStart(pads[0].GetPosition())
            copper.SetEnd(pads[1].GetPosition())
            copper.SetLayer(pcb.F_Cu)
            copper.SetWidth(pcb.FromMM(0.25))
            loaded.Add(copper)
            copper.SetNet(sense)
            self.assertTrue(pcb.SaveBoard(str(board), loaded, True))
            before, after = project_hashes(board), project_hashes(schematic)
            result = invoke(2, "eco", board, schematic, "--brief", FIXTURE / "service-header-brief.json",
                            "--out", board.parent / "runs" / "eco")
            self.assertEqual(result["added_nets"], ["/ADDED_NET"])
            self.assertEqual(result["added_library_aliases"], {"fp-lib-table": ["Service"]})
            self.assertEqual((result["baseline_unconnected"], result["retained_copper_items"]), (1, 1))
            self.assertEqual(tuple(result["verification"][key] for key in ("violations", "unconnected", "parity")),
                             (0, 2, 0))
            result_board = Path(result["board"])
            self.assertIn("stock.pretty/Added.kicad_mod", project_hashes(result_board))
            self.assertEqual(project_hashes(board), before)
            self.assertEqual(project_hashes(schematic), after)

            # Test the normal ECO entry point with a cutout away from the header pins and old trace.
            footprint = pcb.FootprintLoad(str(local), item)
            cutout = pcb.PCB_SHAPE(footprint, pcb.SHAPE_T_RECT)
            cutout.SetLayer(pcb.Edge_Cuts)
            cutout.SetStart(pcb.VECTOR2I(pcb.FromMM(-1), pcb.FromMM(5)))
            cutout.SetEnd(pcb.VECTOR2I(pcb.FromMM(1), pcb.FromMM(7)))
            footprint.Add(cutout)
            pcb.FootprintSave(str(local), footprint)
            refused = invoke(1, "eco", board, schematic, "--brief", FIXTURE / "service-header-brief.json",
                             "--out", board.parent / "runs" / "undeclared-cutout")
            self.assertIn("requires a declared footprint-owned PCB opening", refused["detail"])
            brief_path = edited / "opening.json"
            allowed = json.loads((FIXTURE / "service-header-brief.json").read_text())
            opening = {"owned_edge_cuts": True, "mount_side": "F.Cu", "component_face": "F.Cu",
                       "regions": {"body": [-.5, 5.5, .5, 6.5]}}
            allowed["pcb_openings"] = {"J3": opening}
            brief_path.write_text(json.dumps(allowed))
            declared = invoke(2, "eco", board, schematic, "--brief", brief_path,
                              "--out", board.parent / "runs" / "owned-cutout")
            self.assertTrue(declared["ready_to_route"])
            self.assertEqual(declared["verification"]["violations"], 0)
            self.assertEqual(declared["retained_copper_items"], 1)

            allowed["pcb_openings"]["J3"] = {**opening, "regions": {}}
            brief_path.write_text(json.dumps(allowed))
            malformed = invoke(1, "eco", board, schematic, "--brief", brief_path,
                               "--out", board.parent / "runs" / "malformed-cutout")
            self.assertFalse(malformed["ready_to_route"])
            (local / source.name).write_bytes(source.read_bytes())
            allowed["pcb_openings"]["J3"] = opening
            brief_path.write_text(json.dumps(allowed))
            missing = invoke(2, "eco", board, schematic, "--brief", brief_path,
                             "--out", board.parent / "runs" / "missing-cutout")
            self.assertFalse(missing["ready_to_route"])
            findings = json.loads(Path(missing["placement"]).read_text())["findings"]
            self.assertIn("pcb_owned_cutout_unverified", [finding["rule"] for finding in findings])

            (edited / "stock.pretty" / source.name).write_bytes(source.read_bytes() + b"\n")
            changed = project_hashes(schematic)
            bad = invoke(1, "eco", board, schematic, "--brief", FIXTURE / "service-header-brief.json",
                         "--out", work / "refused")
            self.assertIn("cannot change or remove retained library files", bad["detail"])
            self.assertEqual(project_hashes(board), before)
            self.assertEqual(project_hashes(schematic), changed)


if __name__ == "__main__":
    unittest.main()
