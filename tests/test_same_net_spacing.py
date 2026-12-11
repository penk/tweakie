"""Tests for the selected fabrication profile's separate same-net track rule."""

import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_gerber_spacing import _archive, _flash, _gerber, _path
from tweakie.gerber_spacing import _render, check_copper_archive


CAM_AVAILABLE = all(importlib.util.find_spec(name) for name in ("gerbonara", "shapely"))


def _net(label):
    return f"%TO.N,{label}*%"


def _shafts(first_net, second_net, gap=.18):
    first = [_net(first_net)] if first_net is not None else []
    second = [_net(second_net)] if second_net is not None else []
    pitch = .22 + gap
    return "\n".join([*first, _path([(0, 0), (0, 2)]),
                      *second, _path([(pitch, 0), (pitch, 2)])])


def _legacy(text):
    return "\n".join(
        "G04 #@! " + row[1:-1] if row.startswith(("%TF.", "%TA.", "%TO.", "%TD"))
        else row for row in text.split("\n")
    )


@unittest.skipUnless(CAM_AVAILABLE, "requires tweakie[fabrication]")
class SameNetTrackSpacing(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def archive(self, top, *, name="board.zip", extra="", legacy=False, layers=None):
        data = {"top.gtl": _gerber(1, "Top", top, extra),
                "bottom.gbl": _gerber(2, "Bot")}
        if layers is not None:
            data = layers
        if legacy:
            data = {filename: _legacy(content) for filename, content in data.items()}
        return _archive(self.work / name, data)

    def measure(self, archive, **options):
        return check_copper_archive(archive, min_spacing_mm=.1, same_net_track_spacing_mm=.25,
                                    **options)

    def test_same_net_threshold_is_separate_from_general_spacing(self):
        same = self.measure(self.archive(_shafts("GND", "GND")))
        self.assertEqual(same["status"], "fail")
        layer = same["layers"][0]
        self.assertEqual(layer["general_spacing_status"], "pass")
        check = layer["same_net_track_spacing"]
        self.assertEqual(check["status"], "fail")
        self.assertEqual(len(check["findings"]), 1)
        self.assertEqual(check["findings"][0]["gap_mm"], .18)
        self.assertEqual(check["findings"][0]["max_exposed_facing_run_mm"], 2)
        self.assertEqual(check["findings"][0]["net"], "GND")

        for a, b, gap in (("GND", "VCC", .18), ("GND", "GND", .25), ("GND", "GND", .26)):
            with self.subTest(a=a, b=b, gap=gap):
                archive = self.archive(_shafts(a, b, gap))
                report = self.measure(archive)
                self.assertEqual(report["status"], "pass", report)
                self.assertEqual(report["layers"][1]["same_net_track_spacing"]["active_drawn_conductors"], 0)

    def test_legacy_and_x2_snapshot_sources_across_flash_region_and_strokes(self):
        region = _path([(3, 0), (4, 0), (4, 1), (3, 1), (3, 0)], region=True)
        strokes = _shafts("SDA", "SCL", .06)
        objects = "\n".join([_net("FLASH"), _flash(5, 0), _net("REGION"), region, "D11*", strokes])
        extra = "\n".join(["%TA.AperFunction,Conductor*%", "%ADD11C,0.22*%", "%TD*%"])
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                archive = self.archive(objects, legacy=legacy, extra=extra)
                report = self.measure(archive)
                layer = report["layers"][0]
                self.assertEqual(report["status"], "fail", report)
                self.assertEqual(layer["same_net_track_spacing"]["status"], "pass")
                self.assertEqual(layer["same_net_track_spacing"]["direct_net_labels"], 2)
                [
                    pair,
                ] = [f for f in layer["findings"] if "sources" in f and f["gap_mm"] == .06]
                self.assertEqual({s["plot_object"] for s in pair["sources"]}, {3, 4})
                self.assertEqual({s["net_attribute"][0] for s in pair["sources"]}, {"SDA", "SCL"})
                self.assertEqual(report["archive_sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())

                raw = _gerber(1, "Top", objects, extra)
                _, rendered, _, tracks = _render(_legacy(raw) if legacy else raw, "top.gtl",
                                                  collect_tracks=True)
                self.assertEqual([source["net_attribute"][0] for _, source in rendered],
                                 ["FLASH", "REGION", "SDA", "SCL"])
                self.assertEqual([t.net for t in tracks], ["SDA", "SCL"])
                self.assertEqual([t.aperture_function for t in tracks], ["Conductor", "Conductor"])
        archive = self.archive(objects, extra=extra)
        with patch("tweakie.gerber_spacing._object_attributes", return_value=[]):
            report = self.measure(archive)
        self.assertEqual(report["status"], "unverified")
        self.assertIn("bind Gerber attribute snapshots", report["issues"][0])

    def test_pads_vias_and_local_joins_do_not_count_as_facing_tracks(self):
        # The same-net flash has .19 mm of clear space to the track, less than the track rule.
        objects = "\n".join([_net("GND"), _path([(0, 0), (2, 0), (3, 0)]), _flash(.75, .41)])
        report = self.measure(self.archive(objects))
        self.assertEqual(report["status"], "pass", report)
        self.assertEqual(report["layers"][0]["same_net_track_spacing"]["active_drawn_conductors"], 2)

        corner = "\n".join([_net("GND"), _path([(0, 0), (1, 0)]), _path([(0, .21), (1, .222)])])
        result = self.measure(self.archive(corner))
        self.assertEqual(result["layers"][0]["same_net_track_spacing"]["status"], "pass", result)

    def test_connected_parallel_arms_and_diverging_arms_leave_positive_slots(self):
        arm_pairs = (
            "\n".join([_shafts("GND", "GND"), _path([(0, 0), (.4, 0)])]),
            "\n".join([_net("GND"), _path([(0, 0), (10, 0)]), _path([(0, .215), (10, .415)])]),
        )
        for arms in arm_pairs:
            with self.subTest(arms=arms):
                report = self.measure(self.archive(arms))
                check = report["layers"][0]["same_net_track_spacing"]
                self.assertEqual(check["status"], "fail", report)
                self.assertGreater(check["findings"][0]["gap_mm"], 0)
                self.assertGreater(check["findings"][0]["max_exposed_facing_run_mm"], 1)

    def test_final_composite_obstruction_eliminates_facing_slot(self):
        fill = _path([(-.05, -.4), (.45, -.4), (.45, 2.4), (-.05, 2.4), (-.05, -.4)], region=True)
        report = self.measure(self.archive(_shafts("GND", "GND") + "\n" + fill))
        self.assertEqual(report["status"], "pass", report)
        self.assertEqual(report["layers"][0]["connected_shapes"], 1)

    def test_missing_labels_require_matching_reference_even_at_generous_spacing(self):
        unlabelled = self.archive(_shafts(None, None, .205), legacy=True)
        no_reference = self.measure(unlabelled)
        self.assertEqual(no_reference["status"], "unverified")
        self.assertEqual(no_reference["layers"][0]["same_net_track_spacing"]["unlabelled_conductors"],
                         [1, 2])
        labelled = self.archive(_shafts("GND", "VCC", .205), name="reference.zip")
        verified = self.measure(unlabelled, net_reference_archive=labelled)
        self.assertEqual(verified["status"], "pass", verified)
        self.assertEqual(verified["layers"][0]["same_net_track_spacing"]["companion_net_labels"], 2)
        self.assertEqual(verified["same_net_track_spacing"]["net_reference_sha256"],
                         hashlib.sha256(labelled.read_bytes()).hexdigest())

        bad = self.archive(_shafts("GND", "VCC", .215), name="wrong.zip")
        rejected = self.measure(unlabelled, net_reference_archive=bad)
        self.assertEqual(rejected["status"], "unverified")
        self.assertIn("different composite", rejected["issues"][0])

        split = "\n".join([_net("GND"), _path([(0, 0), (0, 1), (0, 2)]),
                            _net("VCC"), _path([(.425, 0), (.425, 2)])])
        claimed = self.archive(split, name="split-conductor.zip")
        # A same-composite export with different draw decomposition cannot certify source labels.
        changed = self.measure(unlabelled, net_reference_archive=claimed)
        self.assertEqual(changed["status"], "unverified")
        self.assertIn("does not match the plotted conductor objects", changed["issues"][0])

        known = self.archive(_shafts("CLK", "VCC", .205))
        conflict = self.measure(known, net_reference_archive=labelled)
        self.assertEqual(conflict["status"], "unverified")
        self.assertIn("conflicts", conflict["issues"][0])

    def test_single_net_tag_must_not_leak_past_delete(self):
        objects = "\n".join([_net("GND"), _path([(0, 0), (0, 2)]),
                             "%TD.N*%", _path([(.4, 0), (.4, 2)])])
        report = self.measure(self.archive(objects, legacy=True))
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["layers"][0]["same_net_track_spacing"]["unlabelled_conductors"], [2])

    def test_layer_overrides_leave_stroke_classification_separate(self):
        layers = {"top.gtl": _gerber(1, "Top"), "inner.g1": _gerber(2, "Inr", _shafts("SDA", "SCL", .095)),
                  "bottom.gbl": _gerber(3, "Bot")}
        archive = self.archive(None, layers=layers)
        fails = self.measure(archive)
        self.assertEqual(fails["status"], "fail", fails)
        uses_layer_floor = self.measure(archive, layer_spacing_mm={2: .09})
        self.assertEqual(uses_layer_floor["status"], "pass", uses_layer_floor)
        self.assertEqual(uses_layer_floor["layers"][1]["minimum_spacing_mm"], .09)

    def test_curved_conductor_coverage_is_explicit(self):
        arc = "\n".join([_net("GND"), "G75*", "X1000000Y0D02*", "G03X0Y1000000I-1000000J0D01*"])
        report = self.measure(self.archive(arc))
        self.assertEqual(report["layers"][0]["general_spacing_status"], "pass")
        check = report["layers"][0]["same_net_track_spacing"]
        self.assertEqual(check["unsupported_curved_conductors"], [1])
        self.assertEqual(report["status"], "unverified")


if __name__ == "__main__":
    unittest.main()
