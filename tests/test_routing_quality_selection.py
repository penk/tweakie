"""Exercise checkpoint policy selection with deterministic native receipts."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tweakie import routing
from tweakie.project import project_hashes, sha256, write_json


class RoutingQualitySelection(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        project = self.root / "input"
        project.mkdir()
        self.board = project / "fixture.kicad_pcb"
        for path in (self.board, self.board.with_suffix(".kicad_sch"), self.board.with_suffix(".kicad_pro")):
            path.write_text("dummy project member\n", encoding="utf-8")
        self.jar = self.root / "router.jar"
        self.jar.touch()
        self.policy = {"vias": {"max_total": 2}}

    def verification(self, board, *, kicad_cli, output_dir, timeout, routing_quality=None):
        output_dir.mkdir(parents=True, exist_ok=True)
        version = board.read_text(encoding="utf-8").strip()
        unconnected = int(version == "dummy project member")
        quality_status = "incomplete" if version != "within limit" else "complete"
        native_kind = "track_dangling" if version == "needs cleanup" else None
        violations = int(native_kind is not None)
        drc = output_dir / "drc.json"
        log = output_dir / "drc.log"
        write_json(drc, {"native_result": version})
        log.touch()
        result = {
            "status": "incomplete" if unconnected or violations or (routing_quality is not None
                                                                   and quality_status == "incomplete")
                      else "complete",
            "board": str(board), "drc": str(drc), "drc_log": str(log),
            "parity": 0, "violations": violations, "unconnected": unconnected,
            "findings": {"violations": {"by_type": {native_kind: 1} if native_kind else {}}},
            "hashes": {"project_files": project_hashes(board), "drc": sha256(drc)},
        }
        if routing_quality is not None:
            checks = output_dir / "routing-quality-checks.json"
            report = output_dir / "routing-quality.json"
            write_json(checks, routing_quality)
            write_json(report, {"status": quality_status})
            result["routing_quality"] = {
                "status": quality_status, "checks": str(checks), "checks_sha256": sha256(checks),
                "report": str(report), "report_sha256": sha256(report),
            }
        return result

    def test_closed_over_budget_checkpoint_yields_to_passing_checkpoint(self):
        def artifact(action, board, artifact, report, cwd, timeout, *, output=None, **options):
            if action == "import":
                # The first result becomes electrically complete after native stub cleanup,
                # and the distinct second result meets the policy.
                output.write_text("needs cleanup" if artifact.name == "pass.ses" else "within limit",
                                  encoding="utf-8")
            elif action == "prune":
                output.write_text("over limit", encoding="utf-8")
            write_json(report, {})
            return {}

        def run_router(command, job, log, timeout):
            (job / "pass.ses").write_text("first checkpoint", encoding="utf-8")
            (job / "route.ses").write_text("last checkpoint", encoding="utf-8")
            return 0

        with (patch.object(routing, "verify", side_effect=self.verification) as verified,
              patch.object(routing, "_artifact_worker", side_effect=artifact),
              patch.object(routing, "_run", side_effect=run_router)):
            output = self.root / "out"
            result = routing.route_board(self.board, output, kicad_cli="kicad-cli", freerouting_jar=self.jar,
                                         routing_quality=self.policy)

        self.assertEqual(len(result["checked_candidates"]), 2)
        first = result["checked_candidates"][0]
        self.assertTrue(first["checks"][1]["accepted_cleanup"])
        self.assertEqual(first["verification"]["unconnected"], 0)
        self.assertEqual(first["verification"]["routing_quality"]["status"], "incomplete")
        self.assertEqual(result["selected"], "route.ses")
        self.assertEqual(result["status"], "complete")
        quality = result["verification"]["routing_quality"]
        self.assertEqual(Path(quality["report"]), output / "routing-quality.json")
        self.assertEqual(quality["report_sha256"], sha256(Path(quality["report"])))
        self.assertEqual(quality["checks_sha256"], sha256(Path(quality["checks"])))
        self.assertEqual(len(verified.call_args_list), 4)
        self.assertTrue(all(call.kwargs["routing_quality"] == self.policy for call in verified.call_args_list))

    def test_closed_over_budget_input_requires_revision_without_router(self):
        self.board.write_text("over limit", encoding="utf-8")
        baseline = self.verification(self.board, kicad_cli="kicad-cli", output_dir=self.root / "legacy", timeout=60)
        with (patch.object(routing, "verify", side_effect=self.verification) as verified,
              patch.object(routing, "_artifact_worker") as artifact):
            result = routing.route_board(self.board, self.root / "out", kicad_cli="kicad-cli",
                                         baseline=baseline, routing_quality=self.policy)

        verified.assert_called_once()
        artifact.assert_not_called()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["unconnected"], 0)
        self.assertEqual(result["violations"], 0)
        self.assertEqual(result["router_stop"], "input_needs_revision")
        self.assertIn("routing quality", result["detail"])

    def test_only_matching_policy_and_intact_receipt_reuses_cache(self):
        baseline = self.verification(self.board, kicad_cli="kicad-cli", output_dir=self.root / "cached", timeout=60,
                                     routing_quality=self.policy)
        out = self.root / "out"
        with patch.object(routing, "verify", side_effect=self.verification) as verified:
            cached = routing._checked_baseline(self.board, baseline, "kicad-cli", out, 60,
                                               routing_quality=self.policy)
            self.assertIs(cached, baseline)
            verified.assert_not_called()
            routing._checked_baseline(self.board, baseline, "kicad-cli", out, 60,
                                      routing_quality={"vias": {"max_total": 1}})
            verified.assert_called_once()
            Path(baseline["routing_quality"]["report"]).write_text("{}", encoding="utf-8")
            routing._checked_baseline(self.board, baseline, "kicad-cli", out, 60, routing_quality=self.policy)
            self.assertEqual(verified.call_count, 2)

    def test_native_improvement_takes_priority_over_policy(self):
        electrically_closed = {"parity": 0, "violations": 0, "unconnected": 0,
                               "routing_quality": {"status": "incomplete"}}
        still_open = {"parity": 0, "violations": 0, "unconnected": 1,
                      "routing_quality": {"status": "complete"}}
        self.assertLess(routing._score(electrically_closed), routing._score(still_open))


if __name__ == "__main__":
    unittest.main()
