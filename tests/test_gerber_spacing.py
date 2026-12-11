"""Regression tests for the physical copper spacing release gate."""

import hashlib
import importlib.util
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

from tweakie.fabrication import fabricate
from tweakie.gerber_spacing import check_copper_archive


ROOT = Path(__file__).resolve().parents[1]
CAM_AVAILABLE = all(importlib.util.find_spec(name) for name in ("gerbonara", "shapely"))


def _flash(x, y):
    return f"X{round(x * 1_000_000)}Y{round(y * 1_000_000)}D03*"


def _path(points, region=False):
    moves = [f"X{round(x * 1_000_000)}Y{round(y * 1_000_000)}D0{2 if i == 0 else 1}*"
             for i, (x, y) in enumerate(points)]
    return "\n".join(["G36*", *moves, "G37*"] if region else moves)


def _gerber(layer, side, objects=None, extra=""):
    if objects is None:
        objects = _flash(1, 1)
    return "\n".join([f"%TF.FileFunction,Copper,L{layer},{side}*%", "%FSLAX46Y46*%", "%MOMM*%",
                      "%LPD*%", "%ADD10C,0.220*%", extra, "G01*", "D10*", objects, "M02*", ""])


def _archive(destination, files):
    with ZipFile(destination, "w") as archive:
        for name, artwork in files.items():
            archive.writestr(name, artwork)
    return destination


def _parallel(length, spacing=.06):
    pitch = .22 + spacing
    return "\n".join(["%TO.N,ROW4*%", _path([(0, 0), (0, length)]), _path([(pitch, 0), (pitch, length)])])


class ArchiveCoverage(unittest.TestCase):
    def test_missing_inner_and_unavailable_backend_are_unverified(self):
        with tempfile.TemporaryDirectory() as work:
            archive = Path(work) / "board.zip"
            _archive(archive, {"top.gtl": _gerber(1, "Top"), "bottom.gbl": _gerber(4, "Bot")})
            report = check_copper_archive(archive)
            self.assertEqual(report["status"], "unverified", report)
            self.assertIn("Incomplete", report["issues"][0])
            self.assertEqual(report["measured_layers"], 0)

            _archive(archive, {"top.gtl": _gerber(1, "Top"), "bottom.gbl": _gerber(2, "Bot")})
            with patch.dict(sys.modules, {"shapely": None}):
                report = check_copper_archive(archive)
            self.assertEqual(report["status"], "unverified", report)
            self.assertIn("backend unavailable", report["issues"][0])
            self.assertNotEqual(report["archive_sha256"], None)

    def test_job_manifest_cannot_omit_copper_or_override_native_layer_count(self):
        with tempfile.TemporaryDirectory() as work:
            archive = _archive(Path(work) / "board.zip", {
                "top.gtl": _gerber(1, "Top"), "bottom.gbl": _gerber(2, "Bot"),
                "bad.gbrjob": json.dumps({"GeneralSpecs": {"LayerNumber": 2},
                                          "FilesAttributes": [{"Path": "top.gtl", "FileFunction": "Copper,L1,Top"}]}),
            })
            self.assertIn("missing from", check_copper_archive(archive)["issues"][0])
            self.assertIn("disagrees", check_copper_archive(archive, expected_layers=4)["issues"][0])

    def test_unclassified_gerber_cannot_be_ignored(self):
        with tempfile.TemporaryDirectory() as work:
            archive = _archive(Path(work) / "board.zip", {
                "top.gtl": _gerber(1, "Top"), "bottom.gbl": _gerber(2, "Bot"),
                "unclassified.plot": _gerber(3, "Inr").partition("\n")[2],
            })
            self.assertIn("Unidentified Gerber plot", check_copper_archive(archive)["issues"][0])


@unittest.skipUnless(CAM_AVAILABLE, "requires tweakie[fabrication]")
class CopperSpacing(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.archive = self.work / "board.zip"

    def _audit(self, top=None, *, extra="", limit=.0889):
        _archive(self.archive, {"board.gtl": _gerber(1, "Top", top, extra), "board.gbl": _gerber(2, "Bot")})
        return check_copper_archive(self.archive, min_spacing_mm=limit)

    def test_same_net_parallel_strokes_fail_for_short_and_long_runs(self):
        for length in (.065, 4.2):
            with self.subTest(length=length):
                report = self._audit(_parallel(length))
                self.assertEqual(report["status"], "fail", report)
                self.assertEqual(report["measured_layers"], 2)
                self.assertEqual(report["layers"][0]["findings"][0]["gap_mm"], .06)
                self.assertEqual(report["layers"][0]["findings"][0]["sources"][0]["net_attribute"], ["ROW4"])
                self.assertEqual(report["archive_sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual(self._audit(_parallel(.5, .10), limit=.0889)["status"], "pass")
        self.assertEqual(self._audit(_parallel(.5, .0889))["status"], "unverified")

    def test_connected_shape_passes_when_a_third_feature_fills_the_gap(self):
        fill = _path([(-.001, -.2), (.281, -.2), (.281, .9), (-.001, .9), (-.001, -.2)], region=True)
        report = self._audit(_parallel(.7) + "\n" + fill)
        self.assertEqual(report["status"], "pass", report)
        self.assertEqual(report["layers"][0]["connected_shapes"], 1)

    def test_join_to_round_pad_and_diagonal_copper_corner_pass(self):
        objects = "\n".join(["D11*", _flash(.5, 0), "D10*", _path([(0, .25), (.25, 0), (.5, 0)])])
        report = self._audit(objects, extra="%ADD11C,0.550*%")
        self.assertEqual(report["status"], "pass", report)
        triangle_corner = [(0, 0), (1, 0), (1, 1), (.6, 1), (.5, .6), (.4, 1), (0, 1), (0, 0)]
        self.assertEqual(self._audit(_path(triangle_corner, region=True))["status"], "pass")

    def test_connected_copper_narrow_slot_shorter_than_spacing_still_fails(self):
        slot = [(0, 0), (1, 0), (1, .125), (.53, .125), (.53, .06),
                (.47, .06), (.47, .125), (0, .125), (0, 0)]
        report = self._audit(_path(slot, region=True))
        self.assertEqual(report["status"], "fail", report)
        self.assertEqual(report["layers"][0]["connected_shapes"], 1)
        self.assertEqual(report["layers"][0]["findings"][0]["kind"], "connected_copper_notch")
        self.assertEqual(report["layers"][0]["findings"][0]["gap_mm"], .06)

    def test_separated_strokes_still_fail_when_connected_at_their_base(self):
        joined = "\n".join([_parallel(.75), _path([(0, 0), (.28, 0)])])
        report = self._audit(joined)
        self.assertEqual(report["status"], "fail", report)
        self.assertEqual(report["layers"][0]["connected_shapes"], 1)
        findings = report["layers"][0]["findings"]
        self.assertTrue(any(finding["gap_mm"] == .06 for finding in findings), findings)

    def test_clear_polarity_can_cut_space_and_round_flash_cannot_clear_prior_copper(self):
        box = _path([(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)], region=True)
        cut = "\n".join(["%LPC*%", "D11*", _flash(.5, .5)])
        fill = "\n".join(["%LPD*%", "D11*", _flash(.5, .5)])
        extra = "%ADD11R,0.060X1.050*%"
        report = self._audit(box + "\n" + cut, extra=extra)
        self.assertEqual(report["status"], "fail", report)
        self.assertEqual(report["layers"][0]["findings"][0]["gap_mm"], .06)
        self.assertEqual(self._audit(box + "\n" + cut + "\n" + fill, extra=extra)["status"], "pass")
        hole = "\n".join(["D11*", _flash(.5, .5)])
        self.assertEqual(self._audit(box + "\n" + hole, extra="%ADD11C,0.600X0.060*%")["status"], "pass")

    def test_curved_stroke_and_round_flash_measured(self):
        arc = "\n".join(["G75*", "X1000000Y0D02*", "G03X0Y1000000I-1000000J0D01*", "G01*", _flash(1.28, 0)])
        report = self._audit(arc)
        self.assertEqual(report["status"], "fail", report)
        self.assertAlmostEqual(report["layers"][0]["findings"][0]["gap_mm"], .06, places=4)

    def test_inner_layer_checked_and_unsupported_commands_block_partial_pass(self):
        good = _gerber(2, "Inr", _parallel(.9))
        files = {"board.gtl": _gerber(1, "Top"), "board.g1": good,
                 "board.g2": _gerber(3, "Inr"), "board.gbl": _gerber(4, "Bot")}
        _archive(self.archive, files)
        report = check_copper_archive(self.archive)
        self.assertEqual(report["status"], "fail", report)
        self.assertEqual([layer["status"] for layer in report["layers"]], ["pass", "fail", "pass", "pass"])
        self.assertEqual(report["measured_layers"], 4)
        for artwork in (good.replace("G01*", "%SRX2Y1I1J1*%\nG01*"), good + "X1Y1D03*"):
            with self.subTest(artwork=artwork):
                files["board.g1"] = artwork
                _archive(self.archive, files)
                report = check_copper_archive(self.archive)
                self.assertEqual(report["status"], "unverified", report)
                self.assertEqual(report["measured_layers"], 3)
                self.assertEqual(len(report["issues"]), 1)

    def test_cli_applies_the_order_limit_and_reports_the_exact_archive(self):
        report = self._audit(_parallel(.9))
        path = self.work / "audit.json"
        env = {**os.environ, "KICAD_PYTHON": sys.executable}
        command = [str(ROOT / "tweakie"), "check-copper", str(self.archive), "--out", str(path)]
        failure = subprocess.run([*command, "--min-spacing-mil", "3.5"], env=env, capture_output=True, check=False)
        self.assertEqual(failure.returncode, 2, failure.stderr)
        self.assertEqual(json.loads(path.read_bytes())["archive_sha256"], report["archive_sha256"])
        success = subprocess.run([*command, "--min-spacing-mm", ".05"], env=env, capture_output=True, check=False)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(json.loads(path.read_bytes())["status"], "pass")

    @unittest.skipUnless(importlib.util.find_spec("pcbnew"), "requires KiCad Python bindings")
    def test_fabricate_blocks_promotion_and_positive_receipt_binds_published_zip(self):
        board = ROOT / "tests/fixtures/repair/original/monitor.kicad_pcb"
        self._audit(_parallel(.75))
        with ZipFile(self.archive, "a") as archive:
            for name in ("board.gm1", "board.gts", "board.gbs"):
                archive.writestr(name, "M02*\n")
            archive.writestr("board.drl", "M48\n")
        plugin = self.work / "plugin"
        plugin.mkdir()
        netlist = self.work / "netlist.xml"
        netlist.touch()

        def plot_fixture(_plugin, staged, *_unused):
            production = staged.parent / "production"
            production.mkdir()
            shutil.copyfile(self.archive, production / "toolkit.zip")
            return {}

        with ExitStack() as stack:
            stubs = {
                "verify": {"status": "complete"}, "_plugin_path": plugin, "_mask_profile": {"explicit_conflicts": []},
                "export_netlist": netlist, "read_netlist": ({}, {}),
            }
            for name, result in stubs.items():
                stack.enter_context(patch(f"tweakie.fabrication.{name}", return_value=result))
            stack.enter_context(patch("tweakie.fabrication._invoke_toolkit", side_effect=plot_fixture))
            stack.enter_context(patch("tweakie.assembly.prepare_assembly", return_value={}))
            assembly = stack.enter_context(patch("tweakie.assembly.verify_assembly", return_value={"status": "complete"}))
            failed = self.work / "failure"
            failed.mkdir()
            result = fabricate(board, None, None, failed, kicad_cli=None)
            self.assertEqual(result["copper_spacing"]["status"], "fail", result)
            self.assertFalse(result["fabrication_ready"])
            self.assertFalse((failed / "production").exists())
            self.assertTrue((failed / "copper-spacing.json").exists())
            assembly.assert_not_called()

            passed = self.work / "passed"
            passed.mkdir()
            result = fabricate(board, None, None, passed, kicad_cli=None, min_spacing_mm=.05)
            self.assertTrue(result["fabrication_ready"], result)
            self.assertTrue(result["assembly_ready"], result)
            self.assertEqual(result["copper_spacing"]["archive_sha256"], result["artifacts"]["gerbers.zip"]["sha256"])
            self.assertEqual((passed / "production/gerbers.zip").read_bytes(), self.archive.read_bytes())


if __name__ == "__main__":
    unittest.main()
