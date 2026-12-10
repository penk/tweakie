"""Verify procurement identity, DNP and native position reconciliation."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from tweakie.assembly import prepare_assembly, read_assembly_bom, verify_assembly
from tweakie.cli import _parse_args
from tweakie.footprint_fields import sync_symbol_fields
from tweakie.population import Component


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "eco"
PARTS = json.loads((FIXTURE / "assembly-parts.json").read_text())
HEADER = PARTS["parts"]["J1"]["footprint"]
USB = "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12"
SUBSET = FIXTURE / "assembly-subset.csv"


def _write_rows(path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)


class AssemblyChecks(unittest.TestCase):
    def setUp(self):
        import pcbnew

        self.pcb = pcbnew
        self.board = pcbnew.BOARD()
        self.components = {}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bom = Path(self.temp.name) / "bom.csv"
        self.positions = Path(self.temp.name) / "positions.csv"

    def _footprint(self, ref, x, y, *, fpid=HEADER, value="Conn_01x02",
                   back=False, dnp=False, fields=None):
        p = self.pcb
        fp = p.FOOTPRINT(self.board)
        fp.SetReference(ref)
        fp.SetValue(value)
        fp.SetFPID(p.LIB_ID(*fpid.split(":")))
        path = "/" + str(uuid4())
        fp.SetPath(p.KIID_PATH(path))
        fp.SetPosition(p.VECTOR2I(p.FromMM(x), p.FromMM(y)))
        fp.SetLayer(p.B_Cu if back else p.F_Cu)
        fp.SetAttributes(p.FP_THROUGH_HOLE | (p.FP_DNP if dnp else 0))
        for i in range(2):
            pad = p.PAD(fp)
            pad.SetNumber(str(i + 1))
            pad.SetSize(p.VECTOR2I(p.FromMM(1.7), p.FromMM(1.7)))
            pad.SetPosition(p.VECTOR2I(p.FromMM(x), p.FromMM(y + 2.54 * i)))
            fp.Add(pad)
        self.board.Add(fp)
        component = Component(fpid, value, path, fields or {}, {"dnp": ""} if dnp else {})
        self.components[ref] = component
        sync_symbol_fields(fp, component, p)
        return fp

    def test_selected_parts_reconcile_grouped_rows_and_dnp(self):
        self._footprint("J1", 16, 18)
        j2 = self._footprint("J2", 42, 18, back=True, fields={"FT Rotation Offset": "15"})
        self._footprint("J3", 28, 35, dnp=True)
        self.board.GetDesignSettings().SetAuxOrigin(self.pcb.VECTOR2I(1_000_000, 2_000_000))
        selections = {"parts": {ref: PARTS["parts"][ref] for ref in ("J1", "J2")}}
        prepared = prepare_assembly(self.board, self.components, selections, self.pcb)
        self.assertEqual(prepared["status"], "complete")
        self.assertTrue(prepared["excluded"]["J3"]["dnp"])
        self.assertEqual({field.GetName(): field.GetText() for field in j2.GetFields()}["LCSC Part #"],
                         "C2905434")
        bom_columns = ("Designator", "Footprint", "Quantity", "Value", "LCSC Part #")
        pos_columns = ("Designator", "Mid X", "Mid Y", "Rotation", "Layer")
        good_bom = ["J1, J2", HEADER.split(":")[1], 2, "Conn_01x02", "C2905434"]
        row_j1 = ["J1", 15, -17.27, 0, "top"]
        row_j2 = ["J2", 41, -17.27, 195, "bottom"]
        _write_rows(self.bom, bom_columns, [good_bom])
        _write_rows(self.positions, pos_columns, [row_j1, row_j2])
        actual = verify_assembly(prepared, self.bom, self.positions)
        self.assertEqual(actual["status"], "complete", actual)
        self.assertEqual(actual["csv_rows"], {"bom": 1, "positions": 2})

        _write_rows(self.bom, bom_columns, [
            ["J1, J1, J3", HEADER.split(":")[1], 2, "Conn_01x02", "C25804"],
        ])
        _write_rows(self.positions, pos_columns, [row_j1, ["J2", 41, -17.27, 195, "top"]])
        actual = verify_assembly(prepared, self.bom, self.positions)
        self.assertEqual(actual["status"], "incomplete")
        self.assertEqual({finding["kind"] for finding in actual["findings"]}, {
            "bom_identity_mismatch", "quantity_mismatch", "duplicate_designator",
            "unexpected_designator", "position_mismatch", "missing_designator",
        })

    def test_generic_connector_value_cannot_resolve_a_part(self):
        self._footprint("J1", 16, 18, fpid=USB, value="mid-mount connector")
        unresolved = prepare_assembly(self.board, self.components, None, self.pcb)
        self.assertEqual(unresolved["status"], "incomplete")
        self.assertEqual(unresolved["findings"][0]["kind"], "unresolved_part")
        self.assertEqual(unresolved["findings"][0]["reference"], "J1")
        wrong = prepare_assembly(self.board, self.components, {"parts": {"J1": PARTS["parts"]["J1"]}}, self.pcb)
        self.assertEqual(wrong["status"], "incomplete")
        self.assertIn("selected footprint", wrong["findings"][0]["detail"])

    def test_native_part_fields_resolve_and_reject_a_conflicting_selection(self):
        original = {"LCSC Part #": "C2905434", "MPN": "KH-2.54PH180-1X2P-L11.5"}
        self._footprint("J1", 16, 18, fields=original)
        prepared = prepare_assembly(self.board, self.components, None, self.pcb)
        self.assertEqual(prepared["expected_bom"]["J1"]["lcsc"], "C2905434")
        self.assertEqual(prepared["expected_bom"]["J1"]["provenance"], "KiCad field")
        conflicting = {**PARTS["parts"]["J1"], "lcsc": "C25804", "mpn": "0603WAF1002T5E"}
        with self.assertRaisesRegex(ValueError, "source URL identifies C2905434"):
            prepare_assembly(self.board, self.components, {"parts": {"J1": conflicting}}, self.pcb)
        conflicting["source"] = "https://jlcpcb.com/partdetail/26547-0603WAF1002T5E/C25804"
        prepared = prepare_assembly(self.board, self.components, {"parts": {"J1": conflicting}}, self.pcb)
        self.assertEqual(prepared["status"], "incomplete")
        self.assertIn("conflicts", prepared["findings"][0]["detail"])

    def test_submitted_underside_groups_reconcile_exactly(self):
        scope = read_assembly_bom(SUBSET, "bottom")
        diode_refs = sorted(f"D{index}" for index in range(1, 67))
        diode, connector = scope["groups"]
        self.assertEqual(diode, {"references": diode_refs, "package": "D_SOD-123",
                                 "value": "Diode", "lcsc": "C2972760"})
        self.assertEqual(connector, {"references": ["J3"], "value": "TPS65 FFC", "lcsc": "C202118",
                                    "package": "Hirose_FH12-6S-0.5SH_1x06-1MP_P0.50mm_Horizontal"})
        for index, ref in enumerate(diode_refs, start=1):
            self._footprint(ref, index, 18, fpid="Diode_SMD:D_SOD-123", value="1N4148", back=True)
        j3 = self._footprint("J3", 42, 18, fpid=f"Connector_FFC-FPC:{connector['package']}",
                             value="Conn_01x06", back=True)
        unselected = self._footprint("J4", 28, 35, back=True)
        self._footprint("J5", 44, 35)
        prepared = prepare_assembly(self.board, self.components, None, self.pcb, scope=scope)
        self.assertEqual(prepared["status"], "complete", prepared["findings"])
        self.assertEqual(j3.GetValue(), "Conn_01x06")
        self.assertTrue(unselected.GetAttributes() & self.pcb.FP_EXCLUDE_FROM_BOM)
        self.assertTrue(unselected.GetAttributes() & self.pcb.FP_EXCLUDE_FROM_POS_FILES)
        _write_rows(self.bom, ("Designator", "Footprint", "Quantity", "Value", "LCSC Part #"), [
            [", ".join(reversed(diode_refs)), "D_SOD-123", 66, "1N4148", "C2972760"],
            ["J3", connector["package"], 1, "Conn_01x06", "C202118"],
        ])
        rows = [[ref, index, -19.27, 180.0, "bottom"] for index, ref in enumerate(diode_refs, start=1)]
        rows.append(["J3", "42.0000", "-19.2700", "180.0", "bottom"])
        pos_columns = ("Designator", "Mid X", "Mid Y", "Rotation", "Layer")
        _write_rows(self.positions, pos_columns, rows)
        raw_positions = self.positions.read_bytes()
        published = self.bom.with_name("published.csv")
        result = verify_assembly(prepared, self.bom, self.positions, scoped_bom_path=published)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(result["bom_designators"], result["placement_designators"])
        self.assertEqual(result["bom_designators"], [*diode_refs, "J3"])
        self.assertEqual(published.read_bytes(), SUBSET.read_bytes())
        self.assertEqual(self.positions.read_bytes(), raw_positions)

        published.unlink()
        rows[-1][-1] = "top"
        _write_rows(self.positions, pos_columns, rows)
        result = verify_assembly(prepared, self.bom, self.positions, scoped_bom_path=published)
        self.assertEqual([item["kind"] for item in result["findings"]], ["position_mismatch"])
        self.assertFalse(published.exists())

    def test_scope_reports_wrong_side_unknown_excluded_and_incompatible_parts(self):
        scope = read_assembly_bom(SUBSET, "bottom")
        fpid = "Diode_SMD:D_SOD-123"
        self._footprint("D1", 16, 18, fpid=fpid)
        excluded = self._footprint("D2", 28, 18, fpid=fpid, back=True)
        excluded.SetAttributes(excluded.GetAttributes() | self.pcb.FP_EXCLUDE_FROM_POS_FILES)
        self._footprint("D3", 42, 18, fpid=fpid, back=True, fields={"LCSC Part #": "C25804"})
        self._footprint("D4", 42, 35, back=True)
        prepared = prepare_assembly(self.board, self.components, None, self.pcb, scope=scope)
        findings = {item["reference"]: item for item in prepared["findings"]}
        self.assertEqual(prepared["status"], "incomplete")
        self.assertEqual(findings["D1"]["kind"], "selection_side_mismatch")
        self.assertEqual(findings["D2"]["kind"], "selection_excluded_from_positions")
        self.assertIn("C2972760 conflicts with C25804", findings["D3"]["detail"])
        self.assertIn("selected package", findings["D4"]["detail"])
        self.assertEqual(findings["J3"]["kind"], "unknown_selection_reference")

    def test_scope_cli_requires_csv_and_side_together_and_validates_quantity(self):
        args = ["fabricate", "input.kicad_pcb", "--out", "run"]
        with self.assertRaisesRegex(ValueError, "must be used together"):
            _parse_args([*args, "--assembly-side", "bottom"])
        with self.assertRaisesRegex(ValueError, "must be used together"):
            _parse_args([*args, "--assembly-bom", str(SUBSET)])
        parsed = _parse_args([*args, "--assembly-bom", str(SUBSET), "--assembly-side", "bottom"])
        self.assertEqual(parsed.assembly_bom, SUBSET)
        self.assertEqual(parsed.assembly_side, "bottom")
        with self.assertRaisesRegex(ValueError, "not allowed"):
            _parse_args([*args, "--assembly-bom", str(SUBSET), "--assembly-side", "bottom",
                         "--parts", "parts.json"])
        self.bom.write_bytes(SUBSET.read_bytes().replace(b",66,Diode", b",65,Diode"))
        with self.assertRaisesRegex(ValueError, "quantity must match its 66 designators"):
            read_assembly_bom(self.bom, "bottom")


if __name__ == "__main__":
    unittest.main()
