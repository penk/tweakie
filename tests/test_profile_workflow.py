"""Exercise profile selection, persistent staging, routing and the final handoff."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from test_gerber_spacing import CAM_AVAILABLE, _archive, _gerber, _parallel
from tweakie.fab_profiles import get_profile
from tweakie.fabrication import fabricate
from tweakie.profile_workflow import copper_options, profile_cache_matches, selected_profile, stage_project
from tweakie.project import FAB_PROFILE_SUFFIX, copy_project, project_hashes, sha256, write_json
from tweakie.routing import route_board
from tweakie.verification import verify, verify_saved_board


ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "tests/fixtures/repair/original/monitor.kicad_pcb"
TWO_LAYER = "jlcpcb-2l-1oz"
FOUR_LAYER = "jlcpcb-4l-1oz-0.5oz"


class ProfileWorkflow(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.board = copy_project(BOARD, self.work / "input")

    def _saved_check(self, board, *, output_dir, kicad_cli, timeout, critical_checks=None, routing_quality=None):
        output_dir.mkdir(parents=True, exist_ok=True)
        report, drc, log = [output_dir / name for name in ("verification.json", "drc.json", "drc.log")]
        write_json(drc, {"violations": [], "unconnected_items": [], "schematic_parity": []})
        log.touch()
        evidence = {"status": "complete", "board": str(board), "drc": str(drc), "drc_log": str(log),
                    "report": str(report), "violations": 0, "unconnected": 0, "parity": 0,
                    "hashes": {"project_files": project_hashes(board), "drc": sha256(drc)}}
        write_json(report, evidence)
        return evidence

    def _profile_check(self, board, profile, *, out, kicad_cli, timeout, assume_copper_weights):
        self.assertTrue(assume_copper_weights)
        return {"status": "pass", "source_project_hashes": project_hashes(board),
                "blocking_findings": [], "advisories": [{"type": "text_height"}],
                "native_counts": {"violations": 0, "unconnected_items": 0, "schematic_parity": 0}}

    def _bind(self):
        write_json(self.board.with_suffix(FAB_PROFILE_SUFFIX), {"version": 1, "profile": TWO_LAYER})

    def test_discovery_and_explicit_limit_can_only_tighten(self):
        result = subprocess.run([str(ROOT / "tweakie"), "fab-profiles"], check=True, capture_output=True,
                                env={**os.environ, "KICAD_PYTHON": sys.executable})
        catalog = json.loads(result.stdout)
        self.assertEqual([profile["copper_layers"] for profile in catalog["profiles"]], [2, 4, 6])
        self.assertTrue(all(profile["provenance"] and profile["manual_checks"] for profile in catalog["profiles"]))
        profile = get_profile(FOUR_LAYER)
        weak = copper_options(profile, .03)
        self.assertEqual(weak["layer_spacing_mm"], dict(enumerate(profile.layer_spacing_mm, 1)))
        self.assertEqual(weak["same_net_track_spacing_mm"], .25)
        strict = copper_options(profile, .3)
        self.assertEqual(set(strict["layer_spacing_mm"].values()), {.3})
        self.assertEqual(strict["same_net_track_spacing_mm"], .3)
        with self.assertRaisesRegex(ValueError, "requires 4 copper layers"):
            copper_options(profile, .05, 2)

    def test_stage_preserves_schematic_board_custom_rules_and_stricter_settings(self):
        project = self.board.with_suffix(".kicad_pro")
        settings = json.loads(project.read_bytes())
        design = settings.setdefault("board", {}).setdefault("design_settings", {})
        design.setdefault("rules", {})["min_clearance"] = .21
        write_json(project, settings)
        self.board.with_suffix(".kicad_dru").write_text('(version 1)\n# Original custom rules\n')
        before = project_hashes(self.board)
        with (patch("tweakie.verification.verify_saved_board", side_effect=self._saved_check),
              patch("tweakie.fab_profiles.check_native_profile", side_effect=self._profile_check)):
            result = stage_project(self.board, TWO_LAYER, out=self.work / "stage", kicad_cli=None)
        staged = Path(result["board"])
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(result["editable_project_ready"])
        self.assertEqual(project_hashes(self.board), before)
        for path in (staged, staged.with_suffix(".kicad_sch"), staged.with_suffix(".kicad_dru")):
            self.assertEqual(sha256(path), before[path.name])
        rules = json.loads(staged.with_suffix(".kicad_pro").read_bytes())["board"]["design_settings"]["rules"]
        self.assertEqual(rules["min_clearance"], .21)
        self.assertEqual(rules["min_track_width"], .10)
        self.assertEqual(result["verification"]["fab_profile"]["plotted_copper"],
                         {"status": "deferred", "same_net_track_spacing_mm": .25})
        self.assertEqual(result["verification"]["fab_profile"]["blocking_finding_count"], 0)
        self.assertEqual(result["verification"]["fab_profile"]["advisory_count"], 1)
        self.assertTrue(profile_cache_matches(staged, result["verification"]["fab_profile"]))
        self.assertEqual(selected_profile(copy_project(staged, self.work / "second-copy")).slug, TWO_LAYER)
        self.assertIsNone(selected_profile(self.board))
        with self.assertRaisesRegex(ValueError, "already bound"):
            selected_profile(staged, FOUR_LAYER)

    def test_incompatible_stack_never_produces_a_bound_editable_project(self):
        before = project_hashes(self.board)
        with patch("tweakie.verification.verify_saved_board", side_effect=self._saved_check):
            result = stage_project(self.board, FOUR_LAYER, out=self.work / "wrong-stack", kicad_cli=None)
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse(result["editable_project_ready"])
        self.assertEqual(result["rule_staging"]["status"], "fail")
        self.assertFalse((self.work / "wrong-stack/project").exists())
        self.assertEqual(project_hashes(self.board), before)

    def test_verify_keeps_saved_board_findings_when_profile_passes(self):
        def saved_with_violation(*args, **kwargs):
            evidence = self._saved_check(*args, **kwargs)
            evidence.update(status="incomplete", violations=1)
            return evidence

        with (patch("tweakie.verification.verify_saved_board", side_effect=saved_with_violation),
              patch("tweakie.fab_profiles.check_native_profile", side_effect=self._profile_check)):
            result = verify(self.board, kicad_cli=None, output_dir=self.work / "checked", fab_profile=TWO_LAYER)
        self.assertEqual(result["fab_profile"]["status"], "pass")
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["violations"], 1)
        self.assertFalse(self.board.with_suffix(FAB_PROFILE_SUFFIX).exists())

    def test_bound_route_ignores_saved_baseline_that_omits_required_profile(self):
        self._bind()
        before = project_hashes(self.board)
        baseline = self._saved_check(self.board, kicad_cli=None, output_dir=self.work / "baseline", timeout=30)
        rejected = {"status": "fail", "detail": "fixture track too narrow for route profile"}
        with (patch("tweakie.verification.verify_saved_board", side_effect=self._saved_check),
              patch("tweakie.fab_profiles.check_native_profile", return_value=rejected) as profile_check,
              patch("tweakie.routing._artifact_worker", side_effect=AssertionError("route should be gated"))):
            result = route_board(self.board, self.work / "route", kicad_cli=None, baseline=baseline)
        profile_check.assert_called_once()
        self.assertEqual(result["router_stop"], "input_needs_revision")
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["verification"]["fab_profile"]["status"], "fail")
        self.assertEqual(result["verification"]["violations"], 0)
        self.assertEqual(project_hashes(Path(result["board"])), before)

    def test_fabricate_blocks_unverified_bound_profile_before_plotting(self):
        self._bind()
        out = self.work / "fab"
        out.mkdir()
        native = {"status": "unverified", "detail": "fixture profile could not load native rule"}
        with (patch("tweakie.verification.verify_saved_board", side_effect=self._saved_check),
              patch("tweakie.fab_profiles.check_native_profile", return_value=native),
              patch("tweakie.fabrication._plugin_path", side_effect=AssertionError("plotter must not start"))):
            result = fabricate(self.board, None, None, out, kicad_cli=None)
        self.assertFalse(result["fabrication_ready"])
        self.assertEqual(result["verification"]["fab_profile"]["status"], "unverified")
        self.assertFalse((out / "production").exists())

    @unittest.skipUnless(CAM_AVAILABLE, "requires tweakie[fabrication]")
    def test_bound_fabricate_measures_final_same_net_rule_with_weaker_requested_floor(self):
        self._bind()
        out = self.work / "fab"
        out.mkdir()
        artwork = _gerber(1, "Top", _parallel(.9, .12)).replace(
            "%ADD10C,0.220*%", "%TA.AperFunction,Conductor*%\n%ADD10C,0.220*%\n%TD*%")
        archive = _archive(self.work / "toolkit.zip", {
            "board.gtl": artwork, "board.gbl": _gerber(2, "Bot"), "board.gm1": "M02*\n",
            "board.gts": "M02*\n", "board.gbs": "M02*\n", "board.drl": "M48\n",
        })
        plugin = self.work / "plugin"
        plugin.mkdir()
        netlist = self.work / "netlist.xml"
        netlist.touch()

        def plot_fixture(_plugin, staged, *_unused):
            output = staged.parent / "production"
            output.mkdir()
            shutil.copyfile(archive, output / archive.name)
            return {}

        with ExitStack() as stack:
            stubs = {"_plugin_path": plugin, "_mask_profile": {"explicit_conflicts": []},
                     "export_netlist": netlist, "read_netlist": ({}, {})}
            for name, result in stubs.items():
                stack.enter_context(patch(f"tweakie.fabrication.{name}", return_value=result))
            stack.enter_context(patch("tweakie.verification.verify_saved_board", side_effect=self._saved_check))
            stack.enter_context(patch("tweakie.fab_profiles.check_native_profile", side_effect=self._profile_check))
            stack.enter_context(patch("tweakie.fabrication._invoke_toolkit", side_effect=plot_fixture))
            stack.enter_context(patch("tweakie.assembly.prepare_assembly", return_value={}))
            result = fabricate(self.board, None, None, out, kicad_cli=None, min_spacing_mm=.04)
        self.assertFalse(result["fabrication_ready"])
        self.assertFalse((out / "production").exists())
        receipt = json.loads((out / "copper-spacing.json").read_bytes())
        self.assertEqual(receipt["archive_sha256"], sha256(archive))
        self.assertEqual(receipt["minimum_spacing_mm"], .1)
        self.assertEqual(receipt["same_net_track_spacing"]["status"], "fail", receipt)
        self.assertEqual(receipt["fab_profile"]["slug"], TWO_LAYER)


if __name__ == "__main__":
    unittest.main()
