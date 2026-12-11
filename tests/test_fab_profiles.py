import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tweakie.fab_profiles import (
    check_native_profile, get_profile, list_profiles, stage_native_profile,
)
from tweakie.project import project_hashes


class FabProfileTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.board = self.root / "input" / "test.kicad_pcb"
        self.board.parent.mkdir()
        self.profile = get_profile("jlcpcb-4l-1oz-0.5oz")
        self.original_rule = '(version 1)\n(rule "existing rule" (constraint track_width (min 0.3mm)))\n'
        self.board.with_suffix(".kicad_dru").write_text(self.original_rule)
        self.board.with_suffix(".kicad_sch").write_text("(kicad_sch (version 20250114))\n")
        self.board.with_suffix(".kicad_pro").write_text(json.dumps({
            "board": {"design_settings": {
                "rules": {"min_track_width": 0.3, "min_copper_edge_clearance": 0.1},
                "drc_exclusions": ["keep this exclusion in the saved project"],
                "rule_severities": {"text_height": "ignore"},
            }},
        }))
        self.set_board()

    def set_board(self, setup="", copper_names=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")):
        layers = " ".join(f'({i} "{name}" signal)' for i, name in enumerate(copper_names))
        self.board.write_text(f'(kicad_pcb (version 20250131) (layers {layers}) (setup {setup}))\n')

    def test_published_variants(self):
        self.assertEqual([x.copper_layers for x in list_profiles()], [2, 4, 6])
        self.assertEqual(self.profile.copper_weights_oz, (1.0, 0.5, 0.5, 1.0))
        self.assertEqual(self.profile.layer_spacing_mm, (0.09,) * 4)
        self.assertEqual(self.profile.same_net_track_spacing_mm, 0.25)
        self.assertEqual(get_profile("jlcpcb-2l-1oz").min_spacing_mm, 0.10)
        self.assertIn("8af046d6", self.profile.as_dict()["provenance"]["comparison_revision"])
        with self.assertRaisesRegex(ValueError, "Unknown fabrication profile"):
            get_profile("guess")

    def test_staging_uses_order_declaration_and_preserves_saved_rules(self):
        before = project_hashes(self.board)
        staged, audit = stage_native_profile(self.board, self.profile, out=self.root / "stage")
        self.assertEqual(audit["status"], "pass")
        self.assertTrue(all(x["origin"] == "selected_order_profile" for x in audit["stackup"]["copper_weights"]))
        self.assertFalse(any(x["actual_board_weight_verified"] for x in audit["stackup"]["copper_weights"]))
        self.assertEqual(staged.read_bytes(), self.board.read_bytes())
        self.assertEqual(staged.with_suffix(".kicad_sch").read_bytes(), self.board.with_suffix(".kicad_sch").read_bytes())
        self.assertEqual(staged.with_suffix(".kicad_dru").read_text(), self.original_rule)
        props = json.loads(staged.with_suffix(".kicad_pro").read_text())["board"]["design_settings"]
        self.assertEqual(props["rules"]["min_track_width"], 0.3)
        self.assertNotIn("min_track_width", audit["changed_minimums"])
        self.assertEqual(props["rules"]["min_copper_edge_clearance"], 0.2)
        self.assertEqual(props["drc_exclusions"], ["keep this exclusion in the saved project"])
        self.assertEqual(props["rule_severities"], {"text_height": "ignore"})
        self.assertEqual(project_hashes(self.board), before)

    def test_reject_authored_mismatch_even_with_order_declaration(self):
        self.set_board('(stackup (layer "F.Cu" (type "copper") (thickness 0.035)) '
                       '(layer "In1.Cu" (type "copper") (thickness 0.035)))')
        target = self.root / "stage"
        staged, audit = stage_native_profile(self.board, self.profile, out=target)
        self.assertIsNone(staged)
        self.assertFalse(target.exists())
        self.assertEqual(audit["status"], "fail")
        self.assertEqual(audit["stackup"]["issues"][0]["layer"], "In1.Cu")

    def test_explicit_copper_is_read_and_unknown_is_not_invented(self):
        self.set_board('(stackup (layer "F.Cu" (type "copper") (thickness 0.035)) '
                       '(layer "In1.Cu" (type "copper") (thickness 0.0175)))')
        board, audit = stage_native_profile(self.board, self.profile, out=self.root / "stage",
                                            assume_copper_weights=False)
        self.assertIsNone(board)
        self.assertEqual(audit["status"], "unverified")
        self.assertTrue(audit["stackup"]["copper_weights"][1]["authored_matches_selected_order"])
        self.assertEqual({x["layer"] for x in audit["stackup"]["issues"]}, {"In2.Cu", "B.Cu"})

    def test_copper_layer_count_mismatch_skips_native_check(self):
        self.set_board(copper_names=("F.Cu", "B.Cu"))
        with patch("tweakie.fab_profiles._native_check") as native:
            audit = check_native_profile(self.board, self.profile, out=self.root / "audit", kicad_cli="test")
        native.assert_not_called()
        self.assertEqual(audit["status"], "fail")
        self.assertEqual(audit["stackup"]["issues"][0]["kind"], "copper_layer_count_mismatch")

    def test_native_copy_reports_named_fabs_and_leaves_existing_rules_intact(self):
        before = project_hashes(self.board)
        advisory = {"type": "text_height", "severity": "warning",
                    "description": "Tweakie JLCPCB profile: legend text height"}
        failure = {"type": "track_width", "severity": "error",
                   "description": "Tweakie JLCPCB profile: minimum track width"}

        def probe(board, generated, _cli, out, _timeout):
            self.assertEqual(board.with_suffix(".original.kicad_dru").read_text(), self.original_rule)
            self.assertIn('legend text height', generated.read_text())
            self.assertIn("A.Visible", generated.read_text())
            path = out / "rule-probe.log"
            path.write_text("Native rule probe completed\n")
            return {"log": str(path)}

        raw = {"violations": [advisory, failure, {"description": "native unrelated"}],
               "unconnected_items": [{}], "schematic_parity": []}
        with patch("tweakie.fab_profiles._probe_custom_rules", side_effect=probe), \
             patch("tweakie.fab_profiles._native_check", return_value=(raw, [], True)):
            audit = check_native_profile(self.board, self.profile, out=self.root / "audit", kicad_cli="test")
        self.assertEqual(audit["status"], "fail")
        self.assertEqual(audit["blocking_findings"], [failure])
        self.assertEqual(audit["advisories"], [advisory])
        self.assertEqual(audit["native_counts"]["unconnected_items"], 1)
        self.assertIn(self.profile.slug, Path(audit["rules_file"]).read_text())
        self.assertEqual(project_hashes(self.board), before)

    def test_failed_rule_probe_cannot_pass_profile(self):
        with patch("tweakie.fab_profiles._probe_custom_rules", side_effect=RuntimeError("rule probe failed")), \
             patch("tweakie.fab_profiles._native_check") as native:
            audit = check_native_profile(self.board, self.profile, out=self.root / "audit", kicad_cli="test")
        native.assert_not_called()
        self.assertEqual(audit["status"], "unverified")
        self.assertEqual(audit["detail"], "rule probe failed")


if __name__ == "__main__":
    unittest.main()
