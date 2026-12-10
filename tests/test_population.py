"""Verify schematic-only bootstrap, exact identities and fail-closed inputs."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from tweakie.population import read_netlist


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "matrix"
KICAD = (os.environ.get("KICAD_CLI") or shutil.which("kicad-cli")
         or "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")
OUTLINE = {"outer": [[0, 0], [64, 0], [64, 65], [0, 65]], "cutouts": []}


class PopulationWorkflow(unittest.TestCase):
    def setUp(self):
        if sys.prefix == sys.base_prefix:
            self.fail("Use a venv created from KiCad's Python interpreter")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.source = self.work / "source"
        self.source.mkdir()
        for name in ("matrix.kicad_sch", "matrix.kicad_pro"):
            shutil.copyfile(FIXTURE / name, self.source / name)
        self.schematic = self.source / "matrix.kicad_sch"
        self.outline = self.work / "outline.json"
        self.outline.write_text(json.dumps(OUTLINE), encoding="utf-8")

    def invoke(self, status, *args):
        result = subprocess.run(
            [str(ROOT / "tweakie"), *map(str, args)], cwd=self.work,
            env={**os.environ, "KICAD_PYTHON": sys.executable, "KICAD_CLI": KICAD},
            text=True, capture_output=True, timeout=160, check=False,
        )
        self.assertEqual(result.returncode, status, result.stdout[-3000:] + result.stderr[-1500:])
        return json.loads(result.stdout)

    def test_population_preserves_paths_and_repeated_pads(self):
        import pcbnew

        outline = {**OUTLINE, "cutouts": [[[55, 55], [60, 55], [60, 60], [55, 60]]]}
        self.outline.write_text(json.dumps(outline), encoding="utf-8")
        before = {path.name: path.read_bytes() for path in self.source.iterdir()}
        result = self.invoke(0, "populate", self.schematic, "--outline", self.outline,
                             "--out", self.work / "population")
        self.assertEqual((result["components"], result["nets"], result["schematic_endpoints"],
                          result["assigned_physical_pads"]), (8, 8, 16, 32))
        verification = result["verification"]
        self.assertEqual((verification["parity"], verification["unconnected"]), (0, 8))
        board = pcbnew.LoadBoard(result["board"])
        self.assertEqual(len(list(board.GetTracks())), 0)
        outline_poly = pcbnew.SHAPE_POLY_SET()
        if int(pcbnew.GetBuildVersion().split(".", 1)[0]) >= 10:
            closed = board.GetBoardPolygonOutlines(outline_poly, False)
        else:
            closed = board.GetBoardPolygonOutlines(outline_poly)
        self.assertTrue(closed)
        self.assertEqual(outline_poly.HoleCount(0), 1)
        native_netlist = ET.parse(result["netlist"])
        paths = {part.get("ref"): "/" + part.findtext("tstamps")
                 for part in native_netlist.findall("components/comp")}
        fields = {part.get("ref"): {field.get("name"): field.text for field in part.findall("fields/field")
                                    if field.text and field.get("name") != "Footprint"}
                  for part in native_netlist.findall("components/comp")}
        endpoints = {(pin.get("ref"), pin.get("pin")): net.get("name")
                     for net in native_netlist.findall("nets/net") for pin in net.findall("node")}
        seen = set()
        for footprint in board.GetFootprints():
            ref = footprint.GetReference()
            self.assertEqual(footprint.GetPath().AsString(), paths[ref])
            actual_fields = {field.GetName(): field.GetText() for field in footprint.GetFields()}
            for name, value in fields[ref].items():
                self.assertEqual(actual_fields.get(name), value, (ref, name))
            for pad in footprint.Pads():
                endpoint = (ref, pad.GetNumber())
                if endpoint in endpoints:
                    self.assertEqual(pad.GetNetname(), endpoints[endpoint])
                    seen.add(endpoint)
        self.assertEqual(seen, endpoints.keys())
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.source.iterdir()})

    def test_solve_accepts_outline_in_schematic_brief(self):
        brief = json.loads((FIXTURE / "brief.json").read_text(encoding="utf-8"))
        brief["outline"] = OUTLINE
        brief_path = self.work / "brief.json"
        brief_path.write_text(json.dumps(brief), encoding="utf-8")
        result = self.invoke(
            0, "solve", self.schematic, "--brief", brief_path, "--out", self.work / "solve",
            "--timeout", "45", "--max-passes", "12",
        )
        self.assertEqual(result["population"]["status"], "complete")
        verification = result["verification"]
        self.assertEqual((verification["violations"], verification["unconnected"], verification["parity"]),
                         (0, 0, 0))
        self.assertFalse(self.schematic.with_suffix(".kicad_pcb").exists())

    def test_project_library_override_fails_closed_for_missing_file_or_pad(self):
        table = self.source / "fp-lib-table"
        library = self.source / "local-diodes.pretty"
        library.mkdir()
        table.write_text(
            '(fp_lib_table (version 7) (lib (name "Diode_SMD") (type "KiCad") '
            '(uri "${KIPRJMOD}/local-diodes.pretty") (options "") (descr "")))',
            encoding="utf-8",
        )
        result = self.invoke(1, "populate", self.schematic, "--outline", self.outline,
                             "--out", self.work / "missing-file")
        self.assertIn("Missing footprint Diode_SMD:D_SOD-123", result["detail"])
        (library / "D_SOD-123.kicad_mod").write_text(
            '(footprint "D_SOD-123" (version 20240108) (generator pcbnew) (layer "F.Cu")'
            '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))',
            encoding="utf-8",
        )
        result = self.invoke(1, "populate", self.schematic, "--outline", self.outline,
                             "--out", self.work / "missing-pad")
        self.assertIn("lacks schematic pads 2", result["detail"])
        self.assertFalse(self.schematic.with_suffix(".kicad_pcb").exists())

    def test_invalid_net_and_schematic_path_fail_closed(self):
        ref = "D1"
        netlist = self.work / "negative.xml"
        root = ET.fromstring(
            f'<export><components><comp ref="{ref}"><footprint>Diode_SMD:D_SOD-123</footprint>'
            '<sheetpath tstamps="/"/><tstamps>invalid</tstamps></comp></components>'
            f'<nets><net name="A"><node ref="{ref}" pin="1"/></net>'
            f'<net name="B"><node ref="{ref}" pin="1"/></net></nets></export>'
        )
        ET.ElementTree(root).write(netlist)
        with self.assertRaisesRegex(ValueError, "invalid schematic UUID path"):
            read_netlist(netlist)
        root.find("components/comp/tstamps").text = "d31ff09c-93c4-44e3-a487-183f162ba671"
        ET.ElementTree(root).write(netlist)
        with self.assertRaisesRegex(ValueError, "Conflicting schematic net assignments"):
            read_netlist(netlist)


if __name__ == "__main__":
    unittest.main()
