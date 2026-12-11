"""Apply a scoped schematic edit to a copy of a native KiCad board."""

import hashlib
import json
import re
import shutil
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .copper import remove_copper
from .population import _footprint_sources, _set_footprint, export_netlist, read_netlist
from .profile_workflow import profile_passes
from .project import (
    FAB_PROFILE_SUFFIX, _project_layout, check_project, copy_project, project_hashes, read_library_table, sha256,
    write_json,
)
from .verification import verify


_TOKENS = re.compile(r'"(?:[^"\\]|\\.)*"|[()]')
_HEAD = re.compile(r'\(\s*([^\s()]+)')
_NUMBERED_NET = re.compile(r'\(net\s+(\d+)(?:\s+("(?:[^"\\]|\\.)*"))?\s*\)')
_UUID = re.compile(r'\((?:uuid|tstamp)\s+"?([a-fA-F0-9-]+)"?\s*\)')
_ZONE_CACHE = {"filled_polygon", "fill_segments", "filled_areas_thickness"}


def check_output_location(out, *sources):
    for source in sources:
        source = source.resolve(strict=True)
        root = source.parent
        files, directories = _project_layout(source)
        if out == root or out in root.parents or any(
            out == root / item or root / item in out.parents or out in (root / item).parents
            for item in [*files, *directories]
        ):
            raise ValueError(f"Output overlaps an input project member: {out}")


def _pin_map(nets):
    by_ref = defaultdict(dict)
    for name, pins in nets.items():
        for pin in pins:
            by_ref[pin.reference][pin.number] = (name, pin)
    return by_ref


def _edit_plan(plan):
    if plan is None:
        return set(), {}, set(), set()
    if set(plan) - {"replace", "rebind", "ripup_nets", "ripup_uuids"}:
        raise ValueError("ECO changes accept replace, rebind, ripup_nets and ripup_uuids")
    lists = {}
    for key in ("replace", "ripup_nets", "ripup_uuids"):
        items = plan.get(key, [])
        if not isinstance(items, list) or any(not isinstance(item, str) or not item for item in items):
            raise ValueError(f"ECO changes.{key} must list nonempty strings")
        if len(set(items)) != len(items):
            raise ValueError(f"ECO changes.{key} contains duplicates")
        lists[key] = set(items)
    rebind = plan.get("rebind", [])
    if not isinstance(rebind, list):
        raise ValueError("ECO changes.rebind must be a list")
    bindings = {}
    for entry in rebind:
        if (not isinstance(entry, dict) or set(entry) != {"reference", "pad", "from", "to"}
                or not all(isinstance(entry[key], str) and entry[key] for key in ("reference", "pad"))
                or any(entry[key] is not None and (not isinstance(entry[key], str) or not entry[key])
                       for key in ("from", "to")) or entry["from"] == entry["to"]):
            raise ValueError("Each ECO pin rebind needs reference, pad, from and to with distinct net names")
        pin = entry["reference"], entry["pad"]
        if pin in bindings or pin[0] in lists["replace"]:
            raise ValueError(f"Duplicate or replaced pin in ECO rebind: {pin[0]}.{pin[1]}")
        bindings[pin] = entry["from"], entry["to"]
    return lists["replace"], bindings, lists["ripup_nets"], lists["ripup_uuids"]


def _changes(before, old_pins, after, new_pins, *, replacements=(), rebinds=None):
    rebinds = rebinds or {}
    observed_rebinds = set()
    wanted = {component.path: ref for ref, component in after.items()}
    if set(replacements) - (before.keys() & after.keys()):
        raise ValueError("An ECO replacement must name an existing reference in both schematics")
    for ref, component in before.items():
        current = wanted.get(component.path)
        if ref in replacements:
            if current is not None and current != ref:
                raise ValueError(f"ECO cannot transfer the old schematic instance {ref} to {current}")
            if component == after[ref] and old_pins.get(ref, {}) == new_pins.get(ref, {}):
                raise ValueError(f"Declared ECO replacement is unchanged: {ref}")
            continue
        if current != ref:
            if current is not None:
                raise ValueError(f"ECO cannot rename retained reference {ref} to {current}")
            if ref in after:
                raise ValueError(f"ECO cannot replace the schematic instance UUID for {ref}")
            raise ValueError(f"ECO cannot remove retained component {ref}")
        if component != after[ref]:
            raise ValueError(f"ECO cannot change the footprint, value, or symbol fields of {ref}")
        previous, revised = old_pins.get(ref, {}), new_pins.get(ref, {})
        for number in sorted(previous.keys() | revised.keys()):
            old_net, old_pin = previous.get(number, (None, None))
            new_net, new_pin = revised.get(number, (None, None))
            if old_net != new_net:
                if rebinds.get((ref, number)) == (old_net, new_net):
                    observed_rebinds.add((ref, number))
                    continue
                raise ValueError(f"ECO cannot change retained pin {ref}.{number} from {old_net!r} to {new_net!r}")
            if old_pin != new_pin:
                raise ValueError(f"ECO cannot change the function or type of retained pin {ref}.{number}")
    added = sorted(after.keys() - before.keys())
    if observed_rebinds != rebinds.keys():
        raise ValueError("One or more declared ECO pin rebinds are absent from the schematic delta")
    if not added and not replacements and not rebinds:
        raise ValueError("An additive ECO requires at least one new schematic component")
    return added


def _validate_board(board, components, pins, pcb):
    matched = {}
    mechanical_refs = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if fp.GetAttributes() & pcb.FP_BOARD_ONLY:
            mechanical_refs.add(ref.casefold())
            continue
        component = components.get(ref)
        if ref in matched or component is None or fp.GetPath().AsString() != component.path:
            raise ValueError(f"Board footprint {ref} has missing or ambiguous schematic identity")
        if fp.GetFPIDAsString() != component.footprint or fp.GetValue() != component.value:
            raise ValueError(f"Board footprint assignment or value differs for {ref}")
        expected = pins.get(ref, {})
        observed = set()
        for pad in fp.Pads():
            number = pad.GetNumber()
            name, _ = expected.get(number, ("", None))
            if pad.GetNetname() != name:
                raise ValueError(f"Board pad {ref}.{number} has {pad.GetNetname()!r}, expected {name!r}")
            if number in expected:
                observed.add(number)
        if observed != expected.keys():
            raise ValueError(f"Board footprint {ref} lacks mapped pads {', '.join(sorted(expected.keys() - observed))}")
        matched[ref] = fp.m_Uuid.AsString()
    if matched.keys() != components.keys():
        raise ValueError(f"Schematic components missing from board: {', '.join(sorted(components.keys() - matched.keys()))}")
    if any(ref.casefold() in mechanical_refs for ref in matched):
        raise ValueError("A board-only footprint has the same reference as a schematic component")
    if len(set(matched.values())) != len(matched):
        raise ValueError("Board footprints have duplicate UUIDs")
    return matched, mechanical_refs


def _forms(text):
    """Yield the immediate children of a native KiCad s-expression."""
    depth = 0
    for token in _TOKENS.finditer(text):
        if token[0] == "(":
            depth += 1
            if depth == 2:
                start = token.start()
        elif token[0] == ")":
            if depth == 2:
                yield text[start:token.end()], start, token.end()
            depth -= 1
    if depth:
        raise ValueError("Unclosed canonical KiCad document")


def _net_names(forms):
    return {match[1]: match[2] for form in forms
            if (match := _NUMBERED_NET.fullmatch(form)) and match[2] is not None}


def _unquoted_net_names(form, names):
    # KiCad 8 can renumber serialized net IDs when inserting a net.  Text
    # inside quoted properties must never be treated as a native net record.
    parts = []
    end = 0
    for token in _TOKENS.finditer(form):
        if token[0] == "(" and (match := _NUMBERED_NET.match(form, token.start())):
            name = names.get(match[1])
            if name is None or (match[2] is not None and match[2] != name):
                raise ValueError("Inconsistent numbered net in the canonical PCB")
            parts.extend((form[end:token.start()], f"(net {name})"))
            end = match.end()
    return "".join([*parts, form[end:]])


def _zone_without_decoration_cache(form, strip_assigned=False):
    children = list(_forms(form))
    if not strip_assigned and not any(child == '(net "")' for child, _, _ in children):
        return form
    parts = []
    end = 0
    for child, start, stop in children:
        kind = _HEAD.match(child)[1]
        if kind in _ZONE_CACHE:
            parts.append(form[end:start].rstrip())
            end = stop
        elif kind == "fill":
            parts.extend((form[end:start], re.sub(r"^\(fill\s+yes(?=\s|\))", "(fill", child)))
            end = stop
    return "".join([*parts, form[end:]])


def _native_uuid(form):
    return next((match[1] for child, _, _ in _forms(form) if (match := _UUID.fullmatch(child))), None)


def _without_rebound_pins(form, rebound_pads):
    parts = []
    end = 0
    for pad, start, stop in _forms(form):
        if _HEAD.match(pad)[1] != "pad" or _native_uuid(pad) not in rebound_pads:
            continue
        parts.append(form[end:start])
        retained = []
        cursor = 0
        for field, a, b in _forms(pad):
            if _HEAD.match(field)[1] in {"net", "pinfunction", "pintype"}:
                retained.append(pad[cursor:a].rstrip())
                cursor = b
        parts.append("".join([*retained, pad[cursor:]]))
        end = stop
    return "".join([*parts, form[end:]])


def _preserved_digest(path, added_footprints=(), added_nets=(), *, removed_copper=(),
                      rebound_pads=(), recompute_zones=False):
    forms = [form for form, _, _ in _forms(path.read_text(encoding="utf-8"))]
    names = _net_names(forms)
    added_names = {json.dumps(name, ensure_ascii=False) for name in added_nets}
    hashes = []
    for form in forms:
        kind = _HEAD.match(form)[1]
        if kind == "footprint" and _native_uuid(form) in added_footprints:
            continue
        if kind in {"segment", "arc", "via"} and _native_uuid(form) in removed_copper:
            continue
        if kind == "footprint" and rebound_pads:
            form = _without_rebound_pins(form, rebound_pads)
        form = _unquoted_net_names(form, names)
        if kind == "net" and form[5:-1] in added_names:
            continue
        if kind == "zone":
            form = _zone_without_decoration_cache(form, recompute_zones)
        hashes.append(hashlib.sha256(form.encode()).digest())
    return hashlib.sha256(b"".join(sorted(hashes))).hexdigest()


def _schematic_members(source, hashes):
    _, library_dirs = _project_layout(source)
    return {name for name in hashes if name.endswith(".kicad_sch")
            and not any(directory in Path(name).parents for directory in library_dirs)}


def _table_additions(edited, table, retained):
    revised = read_library_table(edited.parent / table)
    changed = sorted(name for name, row in retained.items() if revised.get(name) != row)
    if changed:
        raise ValueError(f"ECO cannot change or remove {table} aliases: {', '.join(changed)}")
    added = revised.keys() - retained.keys()
    for alias in added:
        row = revised[alias]
        uri = row.get("uri", "")
        if not isinstance(uri, str):
            raise ValueError(f"New alias {alias} in {table} has an invalid library URI")
        if uri.startswith(("${KIPRJMOD}/", "$(KIPRJMOD)/")):
            uri = uri.split("/", 1)[1]
        path = (edited.parent / uri).resolve()
        expected = ".pretty" if table == "fp-lib-table" else ".kicad_sym"
        if ("disabled" in row or not isinstance(row.get("type"), str)
                or row["type"].casefold() != "kicad" or row.get("options")
                or not uri or uri.startswith(("$", "~")) or Path(uri).is_absolute()
                or ".." in Path(uri).parts or edited.parent not in path.parents or path.suffix != expected
                or not (path.is_dir() if expected == ".pretty" else path.is_file())):
            raise ValueError(f"New alias {alias} in {table} must use a native project-local {expected} library")
    return added


def _overlay_edited_project(board, edited, original, changed):
    settings = {board.with_suffix(suffix).name for suffix in (".kicad_pro", ".kicad_dru", FAB_PROFILE_SUFFIX)}
    different = sorted(name for name in settings if original.get(name) != changed.get(name))
    if different:
        raise ValueError(f"ECO cannot change baseline project settings or custom rules: {', '.join(different)}")
    old_sheets = _schematic_members(board, original)
    new_sheets = _schematic_members(edited, changed)
    tables = {"fp-lib-table", "sym-lib-table"}
    library_files = original.keys() - old_sheets - settings - tables - {board.name}
    changed_library_files = sorted(name for name in library_files if original[name] != changed.get(name))
    if changed_library_files:
        raise ValueError(f"ECO cannot change or remove retained library files: {', '.join(changed_library_files)}")

    added_aliases = {}
    for table in sorted(tables):
        if table in original and table not in changed:
            raise ValueError(f"ECO cannot remove {table}")
        if table in changed and original.get(table) != changed[table]:
            retained = read_library_table(board.parent / table) if table in original else {}
            added_aliases[table] = sorted(_table_additions(edited, table, retained))
    for name in old_sheets - new_sheets:
        (board.parent / name).unlink()
    revised = {name: digest for name, digest in changed.items() if name not in settings}
    for name, digest in revised.items():
        if original.get(name) == digest:
            continue
        target = board.parent / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(edited.parent / name, target)
    return {**{name: original[name] for name in settings & original.keys()}, **revised}, added_aliases


def _validate_library_aliases(aliases, retained, old_xml):
    footprint_libs = {component.footprint.split(":", 1)[0] for component in retained.values()}
    symbol_libs = {source.get("lib") for source in ET.parse(old_xml).findall("./components/comp/libsource")}
    for table, active in (("fp-lib-table", footprint_libs), ("sym-lib-table", symbol_libs)):
        shadowed = sorted(active.intersection(aliases.get(table, ())))
        if shadowed:
            raise ValueError(f"New {table} aliases would shadow libraries used by retained components: {', '.join(shadowed)}")


def _add_nets(board, added_nets, pcb):
    for name in sorted(added_nets):
        if board.FindNet(name) is not None:
            raise ValueError(f"New schematic net conflicts with existing board net {name!r}")
        board.Add(pcb.NETINFO_ITEM(board, name))


def _bind_pad(board, pad, binding):
    if binding is None:
        pad.SetNetCode(0)
        pad.SetPinFunction("")
        pad.SetPinType("")
        return
    name, pin = binding
    net = board.FindNet(name)
    if net is None:
        raise ValueError(f"{pin.reference}.{pin.number}: existing board has no net {name!r}")
    pad.SetNet(net)
    pad.SetPinFunction(pin.function)
    pad.SetPinType(pin.kind)


def _install(board, installed, components, pins, sources, pcb, *, owned_openings=()):
    for ref in installed:
        component = components[ref]
        source = sources[component.footprint]
        fp = pcb.FootprintLoad(str(source.parent), source.stem)
        if fp is None:
            raise ValueError(f"{ref}: KiCad could not load {component.footprint}")
        if ref not in owned_openings and any(shape.GetLayer() == pcb.Edge_Cuts for shape in fp.GraphicalItems()):
            raise ValueError(f"{ref}: adding Edge.Cuts requires a declared footprint-owned PCB opening")
        fp.SetParent(board)
        _set_footprint(fp, ref, component, pcb)
        board.Add(fp)
        bindings = pins.get(ref, {})
        for pad in fp.Pads():
            if pad.GetNumber() in bindings:
                _bind_pad(board, pad, bindings[pad.GetNumber()])


def _replace_and_rebind(board, replacements, rebinds, pins, pcb):
    rebound_pads = set()
    retained = {fp.GetReference(): fp for fp in board.GetFootprints()
                if not fp.GetAttributes() & pcb.FP_BOARD_ONLY}
    for ref in sorted(replacements):
        fp = retained[ref]
        if fp.IsLocked():
            raise ValueError(f"Cannot replace locked footprint {ref}")
        if any(shape.GetLayer() == pcb.Edge_Cuts for shape in fp.GraphicalItems()):
            raise ValueError(f"Cannot replace {ref} while its footprint owns Edge.Cuts")
        board.RemoveNative(fp)
    for ref, number in sorted(rebinds):
        pads = [pad for pad in retained[ref].Pads() if pad.GetNumber() == number]
        if not pads:
            raise ValueError(f"No physical pads for declared ECO rebind {ref}.{number}")
        for pad in pads:
            rebound_pads.add(pad.m_Uuid.AsString())
            _bind_pad(board, pad, pins.get(ref, {}).get(number))
    return rebound_pads


def _retire_nets(board, retired):
    referenced = {item.GetNetname() for item in [*board.GetTracks(), *board.Zones()]}
    if referenced & retired:
        raise ValueError(f"Retired nets still have tracks or assigned zones: {', '.join(sorted(referenced & retired))}")
    for name in sorted(retired):
        net = board.FindNet(name)
        if net is not None:
            board.RemoveNative(net)


def _save(path, board, pcb):
    if not pcb.SaveBoard(str(path), board, True):
        raise RuntimeError(f"KiCad could not save the ECO board: {path}")


def apply_eco(board_path, edited, brief, out, *, kicad_cli, timeout=30, changes=None):
    """Stage and check an authorized schematic update without touching either input."""
    import pcbnew as pcb

    from .placement import PlacementError, inspect, place_retrofit

    board_path = board_path.resolve(strict=True)
    edited = edited.resolve(strict=True)
    out = out.resolve()
    check_output_location(out, board_path, edited)
    if (board_path.suffix != '.kicad_pcb' or edited.suffix != '.kicad_sch'
            or board_path.stem != edited.stem or board_path.parent == edited.parent):
        raise ValueError("ECO requires a baseline board and a same-named edited schematic in a separate project copy")
    original, changed = project_hashes(board_path), project_hashes(edited)
    replacements, rebinds, ripup_nets, ripup_uuids = _edit_plan(changes)
    try:
        with TemporaryDirectory(prefix="eco-", dir=out) as temp:
            scratch = Path(temp)
            baseline_path = copy_project(board_path, scratch / "baseline")
            check_project(baseline_path, original, include_board=True)
            old_xml = export_netlist(baseline_path.with_suffix(".kicad_sch"), kicad_cli,
                                     out / "netlist-before", timeout)
            work_path = copy_project(baseline_path, scratch / "candidate")
            expected_project, added_aliases = _overlay_edited_project(work_path, edited, original, changed)
            check_project(work_path, expected_project)
            new_xml = export_netlist(work_path.with_suffix(".kicad_sch"), kicad_cli,
                                     out / "netlist-after", timeout)
            before, old_nets = read_netlist(old_xml)
            after, new_nets = read_netlist(new_xml)
            _validate_library_aliases(added_aliases, before, old_xml)
            old_pins, new_pins = _pin_map(old_nets), _pin_map(new_nets)
            additions = _changes(before, old_pins, after, new_pins,
                                 replacements=replacements, rebinds=rebinds)
            installed = sorted(set(additions) | replacements)
            board = pcb.LoadBoard(str(work_path))
            if board is None:
                raise ValueError(f"KiCad could not load the baseline board: {board_path}")
            retained, board_only = _validate_board(board, before, old_pins, pcb)
            if any(ref.casefold() in board_only for ref in additions):
                raise ValueError("An added schematic reference conflicts with a board-only footprint")
            baseline = verify(baseline_path, kicad_cli=kicad_cli, output_dir=out / "baseline-check",
                              timeout=timeout)
            if not profile_passes(baseline):
                raise ValueError(f"ECO baseline fails its native fabrication profile. See {baseline['fab_profile']['report']}")
            if baseline["violations"] or baseline["parity"]:
                raise ValueError(f"ECO baseline must have zero DRC violations and schematic parity differences. See {baseline['drc']}")
            preserved = scratch / "preserved.kicad_pcb"
            _save(preserved, board, pcb)
            selected = {ref: after[ref] for ref in installed}
            sources = _footprint_sources(selected, work_path.parent, kicad_cli, pcb) if selected else {}
            library_hashes = {footprint: sha256(source) for footprint, source in sources.items()}
            added_nets = set(new_nets) - set(old_nets)
            retired_nets = set(old_nets) - set(new_nets)
            affected = (
                {name for ref in replacements for name, _ in old_pins.get(ref, {}).values()}
                | {name for ref in installed for name, _ in new_pins.get(ref, {}).values()}
                | {name for change in rebinds.values() for name in change if name is not None}
            )
            copper_by_uuid = {item.m_Uuid.AsString(): item.GetNetname() for item in board.GetTracks()}
            if ripup_nets - affected or any(copper_by_uuid.get(uid) not in affected for uid in ripup_uuids):
                raise ValueError("ECO copper removal must select existing objects on affected nets")
            removed = remove_copper(board, nets=ripup_nets, uuids=ripup_uuids, require_match=False)
            _add_nets(board, added_nets, pcb)
            rebound = _replace_and_rebind(board, replacements, rebinds, new_pins, pcb)
            openings = brief.get("pcb_openings", {}) if isinstance(brief, dict) else {}
            owned_openings = {
                ref for ref, spec in (openings.items() if isinstance(openings, dict) else ())
                if isinstance(spec, dict) and spec.get("owned_edge_cuts") is True
            }
            _install(board, installed, after, new_pins, sources, pcb, owned_openings=owned_openings)
            _retire_nets(board, retired_nets)
            destructive = bool(replacements or rebinds or removed)
            expected_geometry = _preserved_digest(
                preserved, {retained[ref] for ref in replacements}, retired_nets, removed_copper=removed,
                rebound_pads=rebound, recompute_zones=destructive)
            expected, _ = _validate_board(board, after, new_pins, pcb)
            placement_path = out / "placement.json"
            try:
                placement = place_retrofit(board, brief, installed) if installed else inspect(board, brief)
            except PlacementError as exc:
                write_json(placement_path, exc.report)
                return {"status": "error" if exc.report["status"] == "INVALID_PLACEMENT_INPUT" else "incomplete",
                        "detail": str(exc), "placement": str(placement_path), "ready_to_route": False}
            write_json(placement_path, placement)
            if not board.BuildConnectivity():
                raise RuntimeError("KiCad could not build connectivity after adding footprints")
            zones = board.Zones()
            if len(zones) and not pcb.ZONE_FILLER(board).Fill(zones):
                raise RuntimeError("KiCad could not refill the ECO board")
            _save(work_path, board, pcb)
            saved = pcb.LoadBoard(str(work_path))
            if saved is None:
                raise RuntimeError(f"KiCad could not reload the saved ECO board: {work_path}")
            actual, _ = _validate_board(saved, after, new_pins, pcb)
            if actual != expected or any(actual[ref] != uid for ref, uid in retained.items() if ref not in replacements):
                raise RuntimeError("Saving the ECO changed a footprint UUID")
            actual_geometry = _preserved_digest(
                work_path, {actual[ref] for ref in installed}, added_nets,
                rebound_pads=rebound, recompute_zones=destructive)
            if actual_geometry != expected_geometry:
                raise RuntimeError("ECO changed PCB objects beyond the declared footprint, pin and copper edits")
            if any(sha256(source) != library_hashes[footprint] for footprint, source in sources.items()):
                raise RuntimeError("A footprint library changed during the ECO")
            mechanical_path = out / "mechanical.json"
            mechanical = inspect(saved, brief, new_references=installed or None)
            write_json(mechanical_path, mechanical)
            check_project(work_path, expected_project)
            candidate = copy_project(work_path, out / "project")
            check_project(candidate, project_hashes(work_path), include_board=True)
            check = verify(candidate, kicad_cli=kicad_cli, output_dir=out / "check", timeout=timeout)
            passed = (profile_passes(check) and not check["violations"] and not check["parity"] and mechanical["passes_geometry"]
                      and mechanical["passes_required_coverage"])
            summary = {
                "status": "complete" if passed and not check["unconnected"] else "incomplete",
                "board": str(candidate), "eco": str(out / "eco.json"),
                "added_references": additions, "replaced_references": sorted(replacements),
                "retained_footprints": len(retained) - len(replacements),
                "added_nets": sorted(added_nets), "retired_nets": sorted(retired_nets),
                "affected_nets": sorted(affected), "removed_copper_count": len(removed),
                "retained_copper_items": len(list(saved.GetTracks())),
                "protected_geometry_sha256": expected_geometry,
                "baseline_unconnected": baseline["unconnected"],
                "added_library_aliases": added_aliases,
                "placement": str(placement_path), "mechanical": str(mechanical_path),
                "ready_to_route": bool(passed and check["unconnected"]), "verification": check,
            }
            if not passed:
                summary["detail"] = "The staged board needs a native or mechanical correction before routing"
            write_json(out / "eco.json", {
                **summary, "baseline": baseline, "edited_input_hashes": changed,
                "retained_footprint_uuids": {ref: uid for ref, uid in retained.items() if ref not in replacements},
                "added_footprint_uuids": {ref: actual[ref] for ref in additions},
                "replaced_footprint_uuids": {ref: {"before": retained[ref], "after": actual[ref]}
                                            for ref in replacements},
                "rebound_pad_uuids": sorted(rebound), "removed_copper": removed, "declared_changes": changes,
                "netlists": {"before": {"path": str(old_xml), "sha256": sha256(old_xml)},
                             "after": {"path": str(new_xml), "sha256": sha256(new_xml)}},
                "library_hashes": library_hashes,
            })
            return summary
    finally:
        check_project(board_path, original, include_board=True)
        check_project(edited, changed, include_board=True)
