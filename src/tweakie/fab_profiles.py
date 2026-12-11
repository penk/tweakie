"""Published rigid FR-4 order profiles and an isolated KiCad profile check."""

import json
import math
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .project import check_project, copy_project, project_hashes, sha256, write_json
from .verification import _native_check, _probe_custom_rules


CAPABILITIES_URL = "https://jlcpcb.com/capabilities/Capabilities"
DRUID_REVISION = "8af046d6a1839320a360a4b6790ac11eb27a78ae"
DRUID_URL = f"https://github.com/Cimos/kicad-druid/blob/{DRUID_REVISION}/capabilities/JLCPCB.toml"
_RULE_PREFIX = "Tweakie JLCPCB profile: "
_RULE_SEVERITIES = (
    "annular_width", "assertion_failure", "clearance", "copper_edge_clearance", "drill_out_of_range",
    "hole_clearance", "hole_near_hole", "items_not_allowed", "silk_over_copper", "text_height",
    "text_thickness", "track_width", "via_annular_width", "via_diameter",
)
# The listed values are nominal thickness descriptions, not fabrication tolerances.
_COPPER_THICKNESS_MM = {0.5: 0.018, 1.0: 0.035}
_THICKNESS_MATCH_MM = 0.0025
_PROVENANCE = {"manufacturer": CAPABILITIES_URL, "comparison_source": DRUID_URL,
               "comparison_revision": DRUID_REVISION, "comparison_license": "MIT"}
_MANUAL_CHECKS = (
    "Confirm the selected standard rigid FR-4 order, finished thickness, service and copper weights with the fabricator.",
    "Confirm panelization, castellations, depanelization tabs, mixed mechanical-hole spacing, and routed or V-scored slots.",
    "Review impedance against the ordered stackup and the fabricator's calculator.",
    "Review soldermask, legend, solder-paste and assembly requirements for the selected process and colors.",
    "Check irregular custom pad geometry against the published SMD pad size and any package-specific allowances.",
    "Review process-specific exceptions such as HDI, advanced drill options, special edge finishing and BGA escapes with the fabricator.",
)
_GUIDELINES = {
    "npth_annular_ring_mm": 0.45,
    "silkscreen_stroke_mm": 0.15,
    "silkscreen_height_mm": 1.0,
    "silkscreen_to_pad_mm": 0.15,
}


@dataclass(frozen=True)
class FabProfile:
    slug: str
    outer_copper_oz: float
    inner_copper_oz: tuple
    layer_spacing_mm: tuple
    minimum_track_width_mm: float
    minimum_plated_slot_mm: float
    minimum_pth_annulus_mm: float
    same_net_track_spacing_mm: float = 0.25

    @property
    def copper_layers(self):
        return len(self.layer_spacing_mm)

    @property
    def min_spacing_mm(self):
        """Use the highest layer floor in artwork without layer-specific limits."""
        return max(self.layer_spacing_mm)

    @property
    def copper_weights_oz(self):
        return (self.outer_copper_oz, *self.inner_copper_oz, self.outer_copper_oz)

    def as_dict(self):
        return {
            "slug": self.slug, "fabricator": "JLCPCB", "process": "standard rigid FR-4",
            "copper_layers": self.copper_layers, "copper_weights_oz": list(self.copper_weights_oz),
            "min_spacing_mm": self.min_spacing_mm, "layer_spacing_mm": list(self.layer_spacing_mm),
            "same_net_track_spacing_mm": self.same_net_track_spacing_mm,
            "native_limits_mm": {
                "track_width": self.minimum_track_width_mm, "routed_edge_to_copper": 0.2,
                "via_drill": [0.15, 6.3], "via_diameter": 0.25, "via_annular_ring": 0.05,
                "pth_drill": [0.15, 6.3], "npth_drill": [0.5, 6.3],
                "plated_slot_width": self.minimum_plated_slot_mm, "nonplated_slot_width": 1.0,
                "pth_annular_ring": self.minimum_pth_annulus_mm,
                "via_hole_to_hole": 0.2, "pth_hole_to_hole": 0.45,
                "via_hole_to_track": 0.2, "npth_hole_to_track": 0.2,
                "pth_hole_to_track_outer": 0.28, "pth_hole_to_track_inner": 0.3,
                "inner_via_hole_to_other_net_copper": 0.2,
                "inner_pth_hole_to_other_net_copper": 0.3,
                "pad_to_track_1oz": 0.1, "different_net_smd_pad_to_pad": 0.15,
                "regular_smd_pad_size": [0.25, 0.25],
            },
            "guidelines_mm": dict(_GUIDELINES), "manual_checks": list(_MANUAL_CHECKS),
            "provenance": dict(_PROVENANCE),
        }


_PROFILES = {
    profile.slug: profile for profile in (
        FabProfile("jlcpcb-2l-1oz", 1.0, (), (0.10, 0.10), 0.10, 0.50, 0.18),
        FabProfile("jlcpcb-4l-1oz-0.5oz", 1.0, (0.5,) * 2, (0.09,) * 4, 0.09, 0.35, 0.15),
        FabProfile("jlcpcb-6l-1oz-0.5oz", 1.0, (0.5,) * 4, (0.09,) * 6, 0.09, 0.35, 0.15),
    )
}


def list_profiles():
    return tuple(_PROFILES.values())


def get_profile(slug):
    try:
        return _PROFILES[slug]
    except KeyError:
        raise ValueError(f"Unknown fabrication profile {slug!r}. Available: {', '.join(_PROFILES)}") from None


# The Python bindings expose a board's stackup-present flag but not the
# individual stackup items on all KiCad versions. Read the saved header rather
# than using KiCad's display defaults, which invent 1 oz on an unspecified layer.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+')


def _header_sections(board_path):
    wanted = {"layers", "setup"}
    tokens = iter(_TOKEN.finditer(board_path.read_text(encoding="utf-8-sig")))

    def next_token():
        item = next(tokens, None)
        if item is None:
            raise ValueError("Incomplete KiCad board header")
        return item.group()

    def read_list():
        items = []
        token = next_token()
        while token != ")":
            items.append(read_list() if token == "(" else token)
            token = next_token()
        return items

    if (next_token(), next_token()) != ("(", "kicad_pcb"):
        raise ValueError("Expected a KiCad PCB file")
    result = {}
    while wanted - result.keys():
        token = next_token()
        if token != "(":
            raise ValueError("KiCad board is missing a layers or setup section")
        section = read_list()
        if section and section[0] in wanted:
            if section[0] in result:
                raise ValueError(f"Repeated KiCad board section {section[0]}")
            result[section[0]] = section[1:]
    return result


def _fields(items, key):
    return [item[1:] for item in items if isinstance(item, list) and item and item[0] == key]


def _value(items, key):
    found = _fields(items, key)
    if not found:
        return None
    if len(found) != 1 or len(found[0]) != 1 or not isinstance(found[0][0], str):
        raise ValueError(f"Malformed KiCad stackup field {key}")
    return found[0][0]


def _layer_name(token):
    if not isinstance(token, str):
        raise ValueError("Malformed KiCad layer name")
    return json.loads(token) if token.startswith('"') else token


def _board_stackup(board_path):
    header = _header_sections(board_path)
    copper_layers = []
    for layer in header["layers"]:
        if not isinstance(layer, list) or len(layer) < 3:
            raise ValueError("Malformed KiCad layer declaration")
        name = _layer_name(layer[1])
        if name.endswith(".Cu"):
            copper_layers.append(name)
    if len(set(copper_layers)) != len(copper_layers):
        raise ValueError("KiCad board declares a copper layer twice")
    if not copper_layers or copper_layers[0] != "F.Cu" or copper_layers[-1] != "B.Cu":
        raise ValueError("Cannot determine ordered front and back copper layers")
    stackups = _fields(header["setup"], "stackup")
    if len(stackups) > 1:
        raise ValueError("KiCad board declares multiple stackups")
    thicknesses = {}
    if stackups:
        for entry in _fields(stackups[0], "layer"):
            if not entry:
                raise ValueError("KiCad stackup has an unnamed layer")
            name = _layer_name(entry[0])
            if name in thicknesses:
                raise ValueError(f"KiCad stackup repeats layer {name}")
            if name not in copper_layers:
                if name.endswith(".Cu"):
                    raise ValueError(f"Stackup describes inactive copper layer {name}")
                continue
            layer_type = _value(entry[1:], "type")
            if layer_type is not None and _layer_name(layer_type) != "copper":
                raise ValueError(f"Stackup layer {name} has a noncopper type")
            value = _value(entry[1:], "thickness")
            thickness = None if value is None else float(value)
            if thickness is not None and (not math.isfinite(thickness) or thickness <= 0):
                raise ValueError(f"Invalid authored thickness for copper layer {name}")
            thicknesses[name] = thickness
    return copper_layers, thicknesses


def _stackup_audit(board, profile, assume_copper_weights):
    layers, known = _board_stackup(board)
    issues, metadata = [], []
    if len(layers) != profile.copper_layers:
        issues.append({"kind": "copper_layer_count_mismatch", "actual": len(layers),
                       "expected": profile.copper_layers})
    for name, weight in zip(layers, profile.copper_weights_oz):
        thickness = known.get(name)
        item = {"layer": name, "selected_copper_oz": weight, "authored_thickness_mm": thickness}
        if thickness is None:
            item["origin"] = "selected_order_profile" if assume_copper_weights else "unknown"
            item["actual_board_weight_verified"] = False
            if not assume_copper_weights:
                issues.append({"kind": "unknown_copper_weight", "layer": name})
        else:
            item["origin"] = "authored_kicad_stackup"
            nominal = _COPPER_THICKNESS_MM[weight]
            matches = abs(thickness - nominal) <= _THICKNESS_MATCH_MM
            item["authored_matches_selected_order"] = matches
            item["actual_board_weight_verified"] = False
            if not matches:
                issues.append({"kind": "authored_copper_weight_mismatch", "layer": name,
                               "authored_thickness_mm": thickness, "selected_nominal_thickness_mm": nominal})
        metadata.append(item)
    state = "fail" if any(x["kind"].endswith("mismatch") for x in issues) else "unverified" if issues else "pass"
    return {"status": state, "copper_layers": layers, "copper_weights": metadata, "issues": issues}


def _global_floors(profile):
    # These are process-wide lowest limits. More specific pad and hole rules
    # belong to the separate profile check, not to the existing custom file.
    return {"min_clearance": min(profile.layer_spacing_mm), "min_copper_edge_clearance": 0.2,
            "min_track_width": profile.minimum_track_width_mm,
            "min_through_hole_diameter": 0.15, "min_via_diameter": 0.25,
            "min_via_annular_width": 0.05}


def stage_native_profile(source, profile, *, out, assume_copper_weights=True):
    """Stage monotonic global floors. Existing saved rules and board are byte-identical."""
    source, out = Path(source).resolve(strict=True), Path(out).resolve()
    before = project_hashes(source)
    stackup = _stackup_audit(source, profile, assume_copper_weights)
    audit = {"status": stackup["status"], "profile": profile.as_dict(), "stackup": stackup,
             "board": str(source), "source_project_hashes": before, "changed_minimums": {}}
    if stackup["status"] != "pass":
        return None, audit
    staged = copy_project(source, out)
    settings_path = staged.with_suffix(".kicad_pro")
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    rules = settings.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    for key, floor in _global_floors(profile).items():
        incumbent = rules.get(key)
        if incumbent is not None and (isinstance(incumbent, bool) or not isinstance(incumbent, (float, int))
                                      or not math.isfinite(incumbent) or incumbent < 0):
            raise ValueError(f"Invalid existing KiCad minimum {key}: {incumbent!r}")
        if incumbent is None or incumbent < floor:
            rules[key] = floor
            audit["changed_minimums"][key] = {"original": incumbent, "staged": floor}
    if audit["changed_minimums"]:
        write_json(settings_path, settings)
    check_project(source, before, include_board=True)
    audit["staged_board"] = str(staged)
    return staged, audit


def _rule(name, constraint, minimum=None, maximum=None, *, condition=None, layer=None, assertion=None,
          severity="error"):
    parts = [f'(rule "{_RULE_PREFIX}{name}"', f"  (severity {severity})"]
    if condition:
        parts.append(f'  (condition "{condition}")')
    if layer:
        parts.append(f'  (layer "{layer}")' if "." in layer else f"  (layer {layer})")
    clauses = "".join(f" ({kind} {value:g}mm)" for kind, value in (("min", minimum), ("max", maximum))
                      if value is not None)
    if assertion is not None:
        clauses = f' "{assertion}"'
    parts.append(f"  (constraint {constraint}{clauses})")
    parts.append(")")
    return "\n".join(parts)


def _rule_text(profile):
    via_a, via_b = (f"{obj}.Type == 'Via'" for obj in "AB")
    track_a, track_b = (f"{obj}.Type == 'Track'" for obj in "AB")
    pad_a, pad_b = (f"{obj}.Type == 'Pad'" for obj in "AB")
    pth_a, pth_b = (f"{obj}.Type == 'Pad' && {obj}.Pad_Type == 'Through-hole' && {obj}.isPlated()"
                    for obj in "AB")
    npth_a = "A.Type == 'Pad' && A.Pad_Type == 'NPTH, mechanical'"
    slot = "A.Hole_Size_X != A.Hole_Size_Y"
    other_net = "A.Net != B.Net"
    silk_text = "(A.Type == 'Text' && A.Visible) || A.Type == 'Text Box'"
    rules = [
        _rule("minimum track width", "track_width", profile.minimum_track_width_mm, condition=track_a),
        _rule("track spacing", "clearance", profile.min_spacing_mm,
              condition=f"{track_a} && {track_b} && {other_net}"),
        _rule("pad to track clearance", "clearance", 0.1,
              condition=f"(({pad_a} && {track_b}) || ({track_a} && {pad_b})) && {other_net}"),
        _rule("SMD pad spacing", "clearance", 0.15,
              condition=f"{pad_a} && {pad_b} && A.Pad_Type == 'SMD' && B.Pad_Type == 'SMD' && {other_net}"),
        _rule("regular SMD pad size", "assertion",
              condition=f"{pad_a} && A.Pad_Type == 'SMD' && A.Pad_Shape != 'Custom'",
              assertion="A.Size_X >= 0.25mm && A.Size_Y >= 0.25mm"),
        _rule("routed edge copper clearance", "edge_clearance", 0.2),
        _rule("mechanically drilled via size", "hole_size", 0.15, 6.3, condition=via_a),
        _rule("via diameter", "via_diameter", 0.25, condition=via_a),
        _rule("via annular ring", "annular_width", 0.05, condition=via_a),
        _rule("through vias for standard process", "assertion", condition=via_a,
              assertion="!(A.isBlindBuriedVia() || A.isMicroVia())"),
        _rule("plated round pad drill", "hole_size", 0.15, 6.3, condition=f"{pth_a} && !({slot})"),
        _rule("nonplated round pad drill", "hole_size", 0.5, 6.3, condition=f"{npth_a} && !({slot})"),
        _rule("plated slot width", "hole_size", profile.minimum_plated_slot_mm, 6.3,
              condition=f"{pth_a} && {slot}"),
        _rule("nonplated slot width", "hole_size", 1.0, 6.3, condition=f"{npth_a} && {slot}"),
        _rule("plated slot aspect ratio", "assertion", condition=f"{pth_a} && {slot}",
              assertion="A.Hole_Size_X >= 2 * A.Hole_Size_Y || A.Hole_Size_Y >= 2 * A.Hole_Size_X"),
        _rule("castellated round pad drill", "hole_size", 0.5, 6.3,
              condition="A.Type == 'Pad' && A.Fabrication_Property == 'Castellated pad'"),
        _rule("plated pad annular ring", "annular_width", profile.minimum_pth_annulus_mm, condition=pth_a),
        _rule("via to via hole separation", "hole_to_hole", 0.2, condition=f"{via_a} && {via_b}"),
        _rule("plated pad hole separation", "hole_to_hole", 0.45, condition=f"{pth_a} && {pth_b}"),
        _rule("via hole to track", "hole_clearance", 0.2, condition=f"{via_a} && {track_b} && {other_net}"),
        _rule("nonplated hole to track", "hole_clearance", 0.2, condition=f"{npth_a} && {track_b}"),
        _rule("plated hole to track", "hole_clearance", 0.28, condition=f"{pth_a} && {track_b} && {other_net}"),
        _rule("inner layer via hole to other-net copper", "hole_clearance", 0.2, layer="inner",
              condition=f"{via_a} && {other_net}"),
        _rule("inner layer plated hole to other-net copper", "hole_clearance", 0.3, layer="inner",
              condition=f"{pth_a} && {other_net}"),
        _rule("legend text stroke width", "text_thickness", 0.15, layer="?.SilkS",
              condition=silk_text, severity="warning"),
        _rule("legend text height", "text_height", 1.0, layer="?.SilkS",
              condition=silk_text, severity="warning"),
        _rule("legend clearance to exposed pad", "silk_clearance", 0.15,
              condition=("A.Type == 'Pad' && (B.Type != 'Text' || B.Visible) && "
                         "((A.existsOnLayer('F.Mask') && B.Layer == 'F.SilkS') || "
                         "(A.existsOnLayer('B.Mask') && B.Layer == 'B.SilkS'))"), severity="warning"),
    ]
    weights = ", ".join(f"{weight:g} oz" for weight in profile.copper_weights_oz)
    header = (f"(version 1)\n# {profile.slug}; copper weights in F-to-B order: {weights}\n"
              f"# {CAPABILITIES_URL}\n# Druid comparison: {DRUID_URL}\n\n")
    return header + "\n\n".join(rules) + "\n"


def _profile_copy(board, destination, profile, rules_path):
    inspected = copy_project(board, destination)
    rule_file = inspected.with_suffix(".kicad_dru")
    if rule_file.exists():
        rule_file.rename(rule_file.with_suffix(".original.kicad_dru"))
    rule_file.write_text(_rule_text(profile), encoding="utf-8")
    rules_path.write_bytes(rule_file.read_bytes())
    # Only the independent check copy clears exclusions and enables these
    # diagnostics. The saved-board pass still enforces the real user's rules.
    project = inspected.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    design = data.setdefault("board", {}).setdefault("design_settings", {})
    severities = design.setdefault("rule_severities", {})
    for key in _RULE_SEVERITIES:
        severities[key] = "error"
    design["drc_exclusions"] = []
    write_json(project, data)
    return inspected, rule_file


def check_native_profile(board, profile, *, out, kicad_cli, timeout=30, assume_copper_weights=True):
    """Evaluate profile geometry without overriding or weakening the saved-board DRC."""
    board, out = Path(board).resolve(strict=True), Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    report_path = out / "native-profile.json"
    rules_path = out / "native-profile.kicad_dru"
    if report_path.exists() or rules_path.exists():
        raise ValueError(f"Fabrication profile check output already exists: {out}")
    before = project_hashes(board)
    deadline = time.monotonic() + timeout
    audit = {"board": str(board), "profile": profile.as_dict(), "source_project_hashes": before,
             "status": "unverified", "report": str(report_path), "findings": []}
    try:
        stackup = _stackup_audit(board, profile, assume_copper_weights)
        audit.update(status=stackup["status"], stackup=stackup)
        if stackup["status"] == "pass":
            with tempfile.TemporaryDirectory(prefix="tweakie-fab-profile-") as temp:
                inspected, rules = _profile_copy(board, Path(temp) / "project", profile, rules_path)
                audit["rules_file"] = str(rules_path)
                audit["rules_sha256"] = sha256(rules_path)
                audit["rule_probe"] = _probe_custom_rules(
                    inspected, rules, kicad_cli, out, deadline - time.monotonic())
                probe_log = Path(audit["rule_probe"]["log"]).read_text(encoding="utf-8", errors="replace")
                if re.search(r"(?:rule.*(?:parse|compilation|syntax) error|error (?:parsing|compiling).*rule)",
                             probe_log, flags=re.IGNORECASE):
                    raise RuntimeError(f"KiCad reported a profile rule compilation diagnostic: {audit['rule_probe']['log']}")
                drc_path, log_path = out / "profile-drc.json", out / "profile-drc.log"
                drc, _, _ = _native_check(inspected, kicad_cli, drc_path, log_path, deadline - time.monotonic())
                # A profile pass is about named process-rule violations. Connectivity,
                # parity, and custom DRC are decided by the independent saved-board pass.
                audit["findings"] = [v for v in drc["violations"] if _RULE_PREFIX in v.get("description", "")]
                audit["advisories"] = [v for v in audit["findings"] if v.get("severity") == "warning"]
                audit["blocking_findings"] = [v for v in audit["findings"] if v.get("severity") != "warning"]
                audit.update(status="fail" if audit["blocking_findings"] else "pass", drc=str(drc_path), log=str(log_path),
                             native_counts={key: len(drc[key]) for key in
                                            ("violations", "unconnected_items", "schematic_parity")})
    except (OSError, ValueError, RuntimeError) as exc:
        audit.update(status="unverified", detail=str(exc))
    check_project(board, before, include_board=True)
    write_json(report_path, audit)
    return audit
