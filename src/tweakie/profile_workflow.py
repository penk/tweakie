"""Bind a selected fabrication process to a project and enforce it across checks."""

import json
import math
from pathlib import Path

from .project import FAB_PROFILE_SUFFIX, check_project, project_hashes, sha256, write_json


_BINDING_VERSION = 1
_STAGE_MINIMA = {"min_clearance", "min_copper_edge_clearance", "min_track_width",
                 "min_through_hole_diameter", "min_via_diameter", "min_via_annular_width"}


def selected_profile(board, explicit=None):
    path = board.with_suffix(FAB_PROFILE_SUFFIX)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Invalid fabrication profile binding: {path}")
    if path.is_file():
        binding = json.loads(path.read_bytes())
        if (not isinstance(binding, dict) or set(binding) != {"version", "profile"}
                or type(binding["version"]) is not int or binding["version"] != _BINDING_VERSION
                or not isinstance(binding["profile"], str) or not binding["profile"]):
            raise ValueError(f"Malformed fabrication profile binding: {path}")
        if explicit is not None and explicit != binding["profile"]:
            raise ValueError(f"Project is already bound to fabrication profile {binding['profile']!r}: {path}")
        explicit = binding["profile"]
    if explicit is None:
        return None
    from .fab_profiles import get_profile

    return get_profile(explicit)


def copper_options(profile, minimum_mm=None, expected_layers=None):
    from .gerber_spacing import DEFAULT_SPACING_MM

    if minimum_mm is not None and (type(minimum_mm) not in (int, float)
                                   or not math.isfinite(minimum_mm) or minimum_mm <= 0):
        raise ValueError("Copper spacing must be a positive finite distance in mm")
    if profile is None:
        return {"min_spacing_mm": DEFAULT_SPACING_MM if minimum_mm is None else minimum_mm,
                "expected_layers": expected_layers}
    if expected_layers is not None and expected_layers != profile.copper_layers:
        raise ValueError(f"Fabrication profile {profile.slug!r} requires {profile.copper_layers} copper layers")
    if len(profile.layer_spacing_mm) != profile.copper_layers:
        raise RuntimeError(f"Profile has incomplete copper spacing limits: {profile.slug}")
    by_layer = {index: max(floor, minimum_mm) if minimum_mm is not None else floor
                for index, floor in enumerate(profile.layer_spacing_mm, 1)}
    same_net = profile.same_net_track_spacing_mm
    if minimum_mm is not None:
        same_net = max(same_net, minimum_mm)
    return {"min_spacing_mm": min(by_layer.values()), "expected_layers": profile.copper_layers,
            "layer_spacing_mm": by_layer, "same_net_track_spacing_mm": same_net}


def verify_profile(board, profile, *, out, kicad_cli, timeout):
    from .fab_profiles import check_native_profile

    out.mkdir(parents=True, exist_ok=True)
    if timeout <= 0:
        native = {"status": "unverified", "detail": "Native verification used the available time budget"}
    else:
        native = check_native_profile(board, profile, out=out / "native", kicad_cli=kicad_cli, timeout=timeout,
                                      assume_copper_weights=True)
    if native.get("status") not in {"pass", "fail", "unverified"}:
        raise RuntimeError(f"Unexpected native fabrication profile status: {native.get('status')!r}")
    path = out / "profile-verification.json"
    write_json(path, {"profile": profile.as_dict(), "native": native, "plotted_copper": "deferred"})
    evidence = {"profile": profile.slug, "status": native["status"], "report": str(path),
                "report_sha256": sha256(path), "native_counts": native.get("native_counts"),
                "plotted_copper": {"status": "deferred", "same_net_track_spacing_mm": profile.same_net_track_spacing_mm}}
    if "blocking_findings" in native:
        evidence["blocking_finding_count"] = len(native["blocking_findings"])
    if "advisories" in native:
        evidence["advisory_count"] = len(native["advisories"])
    if native.get("detail"):
        evidence["detail"] = native["detail"]
    return evidence


def profile_passes(verification):
    """Evaluate the profile dimension independently of ordinary design findings and opens."""
    return "fab_profile" not in verification or verification["fab_profile"]["status"] == "pass"


def profile_cache_matches(board, evidence):
    profile = selected_profile(board)
    if profile is None:
        return evidence is None
    if not evidence or evidence.get("profile") != profile.slug:
        return False
    try:
        path = Path(evidence["report"])
        checked = json.loads(path.read_bytes())
        return (sha256(path) == evidence["report_sha256"] and checked["profile"] == profile.as_dict()
                and checked["native"]["status"] == evidence["status"]
                and checked["native"]["source_project_hashes"] == project_hashes(board))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _unchanged_except_rule_floors(source, staged, previous):
    project_name = source.with_suffix(".kicad_pro").name
    after = project_hashes(staged)
    if {key: value for key, value in previous.items() if key != project_name} != {
        key: value for key, value in after.items() if key != project_name
    }:
        raise RuntimeError("Staging changed the board, schematic, custom rules or another protected project member")
    settings = [json.loads(board.with_suffix(".kicad_pro").read_bytes()) for board in (source, staged)]
    original, raised = [content.setdefault("board", {}).setdefault("design_settings", {}).pop("rules", {})
                        for content in settings]
    if settings[0] != settings[1] or original.keys() - raised.keys():
        raise RuntimeError("Staging changed project settings outside additive native fabrication rule floors")
    for key, value in raised.items():
        previous_value = original.get(key)
        if value == previous_value:
            continue
        if (key not in _STAGE_MINIMA or type(value) not in (int, float) or not math.isfinite(value)
                or value < 0 or (key in original and (type(previous_value) not in (int, float)
                                                      or not math.isfinite(previous_value) or value < previous_value))):
            raise RuntimeError(f"Staging lowered or replaced a protected native project rule: {key}")


def stage_project(board, explicit, *, out, kicad_cli, timeout=30):
    from .fab_profiles import stage_native_profile
    from .verification import verify, verify_saved_board

    before = project_hashes(board)
    profile = selected_profile(board, explicit)
    try:
        source = verify_saved_board(board, kicad_cli=kicad_cli, output_dir=out / "source-check", timeout=timeout)
        staged, audit = stage_native_profile(board, profile, out=out / "project", assume_copper_weights=True)
        stage_report = out / "fab-stage.json"
        result = {"status": "incomplete", "profile": profile.slug, "stage_report": str(stage_report),
                  "editable_project_ready": False, "source_verification": source, "rule_staging": audit}
        if staged is None or audit.get("status") != "pass":
            write_json(stage_report, result)
            return result
        _unchanged_except_rule_floors(board, staged, before)
        binding = staged.with_suffix(FAB_PROFILE_SUFFIX)
        write_json(binding, {"version": _BINDING_VERSION, "profile": profile.slug})
        checked = verify(staged, kicad_cli=kicad_cli, output_dir=out / "check", timeout=timeout)
        result.update(status="complete" if source["status"] == checked["status"] == "complete" else "incomplete",
                      board=str(staged), editable_project_ready=True, binding=str(binding),
                      binding_sha256=sha256(binding), verification=checked)
        write_json(stage_report, result)
        return result
    finally:
        check_project(board, before, include_board=True)
