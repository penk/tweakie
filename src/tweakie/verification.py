"""Verify a saved project under its existing settings using KiCad CLI."""

import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

from .project import check_project, copy_project, project_hashes, sha256, write_json


_REQUIRED_CHECKS = {
    "clearance", "copper_edge_clearance", "courtyards_overlap", "duplicate_footprints",
    "extra_footprint", "footprint_symbol_field_mismatch", "footprint_symbol_mismatch",
    "hole_clearance", "hole_near_hole",
    "invalid_outline", "items_not_allowed", "lib_footprint_issues", "lib_footprint_mismatch",
    "malformed_courtyard", "missing_footprint", "net_conflict", "shorting_items",
    "unconnected_items",
}
_REPORT_KEYS = ("violations", "unconnected_items", "schematic_parity")
_RULE_TOKEN = re.compile(r'#.*|"(?:[^"\\]|\\.)*"|[()]|[^\s()#"]+')


def _read_rules(board):
    settings_path = board.with_suffix(".kicad_pro")
    design_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    for key in ("board", "design_settings"):
        if not isinstance(design_settings, dict):
            raise ValueError(f"Invalid KiCad project settings: {settings_path}")
        design_settings = design_settings.get(key, {})
    if not isinstance(design_settings, dict):
        raise ValueError(f"Invalid KiCad design settings: {settings_path}")
    severities = design_settings.get("rule_severities", {})
    exclusions = design_settings.get("drc_exclusions", [])
    if not isinstance(severities, dict) or not isinstance(exclusions, list):
        raise ValueError(f"Invalid KiCad DRC settings: {settings_path}")
    disabled = sorted(key for key in _REQUIRED_CHECKS if key in severities
                      and severities[key] not in ("error", "warning"))
    if disabled:
        raise ValueError(f"Mandatory KiCad checks disabled in project: {', '.join(disabled)}")
    return {
        "exclusions": len(exclusions),
        "ignored_checks": sorted(key for key, severity in severities.items() if severity == "ignore"),
        "mandatory_severities": {key: severities.get(key, "KiCad default")
                                 for key in sorted(_REQUIRED_CHECKS)},
    }


def _native_check(board_path, kicad_cli, drc_path, log_path, timeout):
    if timeout <= 0:
        raise RuntimeError(f"No time left for KiCad verification: {drc_path}")
    if drc_path.exists() or log_path.exists():
        raise ValueError(f"Verification output already exists: {drc_path.parent}")
    command = [
        str(kicad_cli), "pcb", "drc", "--schematic-parity", "--severity-all",
        "--all-track-errors", "--exit-code-violations", "--format", "json",
        "--output", str(drc_path), str(board_path),
    ]
    try:
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"}
        result = subprocess.run(command, cwd=board_path.parent, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        log_path.write_bytes(exc.output or b"")
        raise RuntimeError(f"KiCad verification timed out after {timeout} seconds. See {log_path}") from exc
    log_path.write_bytes(result.stdout)
    if result.returncode not in {0, 5} or not drc_path.is_file():
        raise RuntimeError(f"KiCad verification failed with exit {result.returncode}. See {log_path}")
    diagnostics = result.stdout.lower()
    if (b"schematic parity issues" not in diagnostics
            or b"failed to find schematic" in diagnostics
            or b"failed to fetch schematic netlist" in diagnostics):
        raise RuntimeError(f"KiCad did not complete schematic parity. See {log_path}")
    report = json.loads(drc_path.read_text(encoding="utf-8"))
    if report.get("source") != board_path.name or not all(
        isinstance(report.get(key), list) for key in _REPORT_KEYS
    ):
        raise RuntimeError(f"KiCad verification report is missing the board or a required check: {drc_path}")
    has_findings = any(report[key] for key in _REPORT_KEYS)
    if (result.returncode == 5) != has_findings:
        raise RuntimeError(f"KiCad exit code and JSON findings disagree: {drc_path}")
    return report, command, has_findings


def _probe_custom_rules(board, custom_rules, kicad_cli, out, timeout):
    contents = custom_rules.read_bytes()
    tokens = [token for token in _RULE_TOKEN.findall(contents.decode("utf-8-sig"))
              if not token.startswith("#")]
    if tokens[:4] != ["(", "version", "1", ")"]:
        raise ValueError(f"Expected a KiCad version 1 custom rule file: {custom_rules}")
    if any((start, keyword, value) in {("(", "severity", "ignore"), ("(", "severity", "exclusion")}
           for start, keyword, value in zip(tokens, tokens[1:], tokens[2:])):
        raise ValueError(f"Custom rule severity overrides can suppress mandatory checks: {custom_rules}")

    drc_path = out / "rule-probe.json"
    log_path = out / "rule-probe.log"
    marker = f"tweakie rule probe {uuid.uuid4()}"
    # KiCad 8 can use default rules after silently rejecting a malformed file.
    # An appended failing assertion proves it read through the custom file.
    with tempfile.TemporaryDirectory(prefix="tweakie-rule-probe-") as tmp:
        probe = copy_project(board, Path(tmp) / "project")
        probe.with_suffix(".kicad_dru").write_bytes(
            contents + (
                f'\n(rule "{marker}" (severity error) (constraint assertion "1 == 0"))\n'
            ).encode()
        )
        report, _, _ = _native_check(probe, kicad_cli, drc_path, log_path, timeout)
    if not any(item.get("type") == "assertion_failure" and marker in item.get("description", "")
               for item in report["violations"]):
        raise RuntimeError(f"KiCad could not prove it loaded the custom rules. See {drc_path}")
    return {"report": str(drc_path), "log": str(log_path), "rules_sha256": sha256(custom_rules)}


def verify_saved_board(board_path, *, kicad_cli, output_dir, timeout=30, critical_checks=None, routing_quality=None):
    """Run the saved project's original checks, without a fabrication profile pass."""
    deadline = time.monotonic() + timeout
    board_path = board_path.resolve(strict=True)
    output_dir = output_dir.resolve()
    before = project_hashes(board_path)
    rules = _read_rules(board_path)
    if routing_quality is not None:
        from .routing_quality import validate

        validate(routing_quality)
    output_dir.mkdir(parents=True, exist_ok=True)
    custom_rules = board_path.with_suffix(".kicad_dru")
    if custom_rules.is_file():
        rules["custom_rule_probe"] = _probe_custom_rules(
            board_path, custom_rules, kicad_cli, output_dir, deadline - time.monotonic()
        )
    drc_path = output_dir / "drc.json"
    log_path = output_dir / "drc.log"
    report, command, has_findings = _native_check(
        board_path, kicad_cli, drc_path, log_path, deadline - time.monotonic()
    )
    check_project(board_path, before, include_board=True)
    findings = {
        key: {"by_type": dict(Counter(item.get("type", "unknown") for item in report[key])),
              "examples": report[key][:5]}
        for key in _REPORT_KEYS
    }
    summary = {
        "status": "incomplete" if has_findings else "complete",
        "board": str(board_path),
        "violations": len(report["violations"]),
        "unconnected": len(report["unconnected_items"]),
        "parity": len(report["schematic_parity"]),
        "drc": str(drc_path),
        "drc_log": str(log_path),
        "report": str(output_dir / "verification.json"),
        "kicad_version": report.get("kicad_version"),
        "command": command,
        "rules": rules,
        "findings": findings,
        "hashes": {"project_files": before, "drc": sha256(drc_path)},
    }
    if critical_checks is not None:
        import pcbnew

        from .critical import measure

        checks_path = output_dir / "critical-checks.json"
        critical_path = output_dir / "critical.json"
        write_json(checks_path, critical_checks)
        checked = measure(pcbnew.LoadBoard(str(board_path)), critical_checks, pcbnew)
        write_json(critical_path, checked)
        check_project(board_path, before, include_board=True)
        protection_findings = []
        for item in checked.get("protection", ()):
            if item["status"] == "complete":
                continue
            orientations = []
            for channel in item["channels"]:
                for orientation, finding in channel["orientations"].items():
                    if finding["status"] != "complete":
                        orientations.append({"channel": channel["name"], "orientation": orientation,
                                             "entry_pad": finding["entry_pad"], "paths": finding["failed_paths"],
                                             "findings": finding["findings"]})
            protection_findings.append({
                "name": item["name"],
                "orientations": orientations,
                "returns": [finding for finding in item["returns"] if finding["findings"]],
                "auxiliary_paths": {name: status for name, status in item["auxiliary_paths"].items()
                                    if status != "complete"},
            })
        summary["critical"] = {
            "status": checked["status"], "report": str(critical_path),
            "checks": str(checks_path), "checks_sha256": sha256(checks_path), "impedance": checked["impedance"],
            "findings": {name: item["findings"] for name, item in checked["paths"].items() if item["findings"]},
            "pair_findings": [item for item in checked["pairs"] if item["status"] != "complete"],
            "protection_findings": protection_findings,
        }
        if checked["status"] != "complete":
            summary["status"] = "incomplete"
    if routing_quality is not None:
        import pcbnew

        from .routing_quality import measure

        checks_path = output_dir / "routing-quality-checks.json"
        quality_path = output_dir / "routing-quality.json"
        write_json(checks_path, routing_quality)
        quality = measure(pcbnew.LoadBoard(str(board_path)), routing_quality, pcbnew)
        write_json(quality_path, quality)
        check_project(board_path, before, include_board=True)
        branch_fields = {"net", "tap", "trunk_start", "trunk_end", "branch_length_mm", "max_branch_length_mm",
                         "join_mm", "join_layer", "vias", "status", "findings"}
        summary["routing_quality"] = {
            "status": quality["status"], "report": str(quality_path), "report_sha256": sha256(quality_path),
            "checks": str(checks_path), "checks_sha256": sha256(checks_path),
            "findings": {name: {key: value for key, value in branch.items() if key in branch_fields}
                         for name, branch in quality["branches"].items() if branch["status"] != "complete"},
        }
        if "vias" in quality:
            summary["routing_quality"]["vias"] = quality["vias"]
        if quality["status"] != "complete":
            summary["status"] = "incomplete"
    write_json(Path(summary["report"]), summary)
    return summary


def verify(board_path, *, kicad_cli, output_dir, timeout=30, critical_checks=None, routing_quality=None,
           fab_profile=None):
    """Require both the saved rules and any selected or project-bound fabrication profile."""
    from .profile_workflow import selected_profile

    profile = selected_profile(board_path, fab_profile)
    start = time.monotonic()
    result = verify_saved_board(board_path, kicad_cli=kicad_cli, output_dir=output_dir, timeout=timeout,
                                critical_checks=critical_checks, routing_quality=routing_quality)
    if profile is not None:
        from .profile_workflow import verify_profile

        result["fab_profile"] = verify_profile(board_path, profile, out=output_dir / "fab-profile",
                                                kicad_cli=kicad_cli, timeout=timeout - (time.monotonic() - start))
        if result["fab_profile"]["status"] != "pass":
            result["status"] = "incomplete"
        check_project(board_path, result["hashes"]["project_files"], include_board=True)
        write_json(Path(result["report"]), result)
    return result
