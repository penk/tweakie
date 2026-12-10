"""KiCad native worker for the DSN/SES transport."""

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import pcbnew

from tweakie.mechanical import board_polygon


def load_board(path):
    board = pcbnew.LoadBoard(str(path))
    if board is None:
        raise RuntimeError(f"KiCad could not load board: {path}")
    return board


def save_board(path, board):
    if not pcbnew.SaveBoard(str(path), board, True):
        raise RuntimeError(f"KiCad could not save board: {path}")


def _transport_refs(board):
    footprints = sorted(board.GetFootprints(), key=lambda fp: fp.m_Uuid.AsString())
    counts = Counter(fp.GetReference() for fp in footprints)
    used = set(counts)
    renamed = {}
    for footprint in footprints:
        ref = footprint.GetReference()
        if ref not in ("", "REF**") and counts[ref] == 1:
            continue
        if not footprint.GetAttributes() & pcbnew.FP_BOARD_ONLY:
            raise ValueError(f"Routing requires unique schematic footprint references: {ref!r}")
        number = len(renamed) + 1
        while f"ROUTER_MECH_{number}" in used:
            number += 1
        transport_ref = f"ROUTER_MECH_{number}"
        footprint.SetReference(transport_ref)
        renamed[footprint.m_Uuid.AsString()] = transport_ref
        used.add(transport_ref)
    return renamed


def _inset_outline(board, retained):
    """Derive transport clearance from the project and keep the real outline in KiCad."""
    outline, closed = board_polygon(board)
    if not closed or outline.OutlineCount() != 1:
        raise ValueError("Routing requires one closed outer outline with optional cutouts")
    edge_clearance = board.GetDesignSettings().m_CopperEdgeClearance
    if not edge_clearance:
        return 0
    approximation = pcbnew.FromMM(0.01)
    # Freerouting also applies clearance to this inset; keep the safety offset
    # conservative because a DSN's clearance classes can vary by net and layer.
    inset = edge_clearance + approximation
    outline.Deflate(inset, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, approximation)
    if outline.OutlineCount() != 1:
        raise ValueError("Copper-edge clearance leaves no single connected routing outline")

    for item in board.GetDrawings():
        if item.GetLayer() == pcbnew.Edge_Cuts:
            retained.append(item)
    for item in retained:
        board.RemoveNative(item)
    for footprint in board.GetFootprints():
        for item in list(footprint.GraphicalItems()):
            if item.GetLayer() == pcbnew.Edge_Cuts:
                retained.append(item)
                footprint.RemoveNative(item)

    # Expanded holes can merge or join the outside edge. Give KiCad complete
    # rings so it cannot misconnect the closely spaced ends of short segments.
    contours = [outline.Outline(0), *(outline.Hole(0, hole) for hole in range(outline.HoleCount(0)))]
    for contour in contours:
        points = pcbnew.VECTOR_VECTOR2I()
        for index in range(contour.PointCount()):
            points.append(contour.CPoint(index))
        shape = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_POLY)
        shape.SetLayer(pcbnew.Edge_Cuts)
        shape.SetPolyPoints(points)
        board.Add(shape)

    exported, closed = board_polygon(board)
    if not closed or exported.OutlineCount() != 1 or exported.HoleCount(0) != outline.HoleCount(0):
        raise ValueError("KiCad could not reconstruct the clearance-adjusted outline for DSN export")
    return inset


def _lock_seed(board, drc_path, nets_path):
    tracks = list(board.GetTracks())
    if not tracks:
        return []
    endpoints = {}
    for footprint in board.GetFootprints():
        endpoints.update({pad.m_Uuid.AsString(): pad.GetNetname() for pad in footprint.Pads()})
    for item in [*tracks, *board.Zones()]:
        endpoints[item.m_Uuid.AsString()] = item.GetNetname()
    report = json.loads(drc_path.read_text(encoding="utf-8"))
    nets = set()
    for finding in report["unconnected_items"]:
        names = {endpoints.get(item["uuid"]) for item in finding["items"]} - {None, ""}
        if len(names) != 1:
            raise ValueError("Could not identify one native net for an unconnected KiCad finding")
        name = names.pop()
        if "\r" in name or "\n" in name:
            raise ValueError("Routing an open net containing a line break is unsupported")
        nets.add(name)
    for track in tracks:
        if track.GetClass() == "PCB_TRACK" or (isinstance(track, pcbnew.PCB_VIA)
                                             and track.GetViaType() == pcbnew.VIATYPE_THROUGH):
            track.SetLocked(True)
        else:
            raise ValueError("Preserved seed copper must use straight segments and through vias")
    if nets:
        nets_path.write_text("\n".join(sorted(nets)) + "\n", encoding="utf-8")
    return sorted(nets)


_DSN_CLEARANCE = re.compile(r"^([ \t]*\(clearance[ \t]+)(\d+(?:\.\d+)?)([ \t]*\))", re.M)


def _guard_dsn_clearance(path, guard_um):
    if not guard_um:
        return 0
    design = path.read_text(encoding="utf-8")
    if not re.search(r"^[ \t]*\(unit[ \t]+um\)", design, re.M):
        raise ValueError("Router clearance guard requires KiCad's micrometre DSN units")
    # Native KiCad still checks the original project rules. Keep the special
    # pad-to-pad clearance overrides and preserve the original trace widths.
    adjusted, count = _DSN_CLEARANCE.subn(
        lambda match: f"{match[1]}{float(match[2]) + guard_um:g}{match[3]}", design)
    if not count:
        raise ValueError("No default or net-class clearance rules were found in the KiCad DSN")
    path.write_text(adjusted, encoding="utf-8")
    return count


def export_dsn(board_path, dsn_path, drc_path, clearance_guard_um=0):
    board = load_board(board_path)
    if board_path.with_suffix(".kicad_dru").is_file():
        raise ValueError("Routing with a custom .kicad_dru file is unsupported by this DSN adapter")
    tracks = list(board.GetTracks())
    if tracks and drc_path is None:
        raise ValueError("Preserving existing routed copper requires a checked open-net report")
    repair_nets = _lock_seed(board, drc_path, dsn_path.with_name("repair-nets.txt"))
    renamed = _transport_refs(board)
    retained = []
    inset = _inset_outline(board, retained)
    deferred_zones = []
    for zone in list(board.Zones()):
        # A decorative, unnetted fill is not a routing plane. KiCad refills the
        # exact zone after routing; keepouts and assigned planes stay in the DSN.
        if not zone.GetIsRuleArea() and zone.IsOnCopperLayer() and zone.GetNetCode() == 0:
            deferred_zones.append(zone.m_Uuid.AsString())
            retained.append(zone)
            board.RemoveNative(zone)
    if not pcbnew.ExportSpecctraDSN(board, str(dsn_path)) or not dsn_path.stat().st_size:
        raise RuntimeError("KiCad DSN export produced no design")
    guarded_rules = _guard_dsn_clearance(dsn_path, clearance_guard_um)
    return {"renamed_board_only_footprints": renamed, "deferred_zones": deferred_zones,
            "seed_segments": sum(not isinstance(item, pcbnew.PCB_VIA) for item in tracks),
            "seed_vias": sum(isinstance(item, pcbnew.PCB_VIA) for item in tracks),
            "repair_nets": repair_nets,
            "outline_inset_mm": pcbnew.ToMM(inset),
            "clearance_guard_mm": clearance_guard_um / 1000, "guarded_clearance_rules": guarded_rules}


_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]', re.S)
_FORM = re.compile(r'\(\s*([^\s()]+)')
_ROUTED_ITEMS = {"segment", "arc", "via"}
_ZONE_FILL = {"filled_polygon", "fill_segments", "filled_areas_thickness"}
_FILLED_FLAG = re.compile(r"(\(\s*fill)\s+yes(?=\s|\))")
_EMPTY_ZONE_DEFAULTS = re.compile(r"\(\s*zone_defaults\s*\)")
_DANGLING = {"track_dangling", "via_dangling"}


def _protected_digest(path, generated=()):
    """Hash canonical KiCad forms, excluding routed items and computed fill."""
    content = path.read_text(encoding="utf-8")
    digest = hashlib.sha256()
    stack = []
    start = None
    selection_start = 0
    for match in _TOKEN.finditer(content):
        if match[0] == "(":
            form = _FORM.match(content, match.start())
            kind = form[1] if form else ""
            stack.append(kind)
            if start is None and stack == ["kicad_pcb", "setup", "zone_defaults"]:
                empty_defaults = _EMPTY_ZONE_DEFAULTS.match(content, match.start())
                if empty_defaults:
                    digest.update(content[selection_start:match.start()].rstrip().encode())
                    selection_start = empty_defaults.end()
            if start is None and kind == "fill" and len(stack) >= 3 and stack[-2] == "zone":
                filled = _FILLED_FLAG.match(content, match.start())
                if filled:
                    digest.update(content[selection_start:filled.end(1)].encode())
                    selection_start = filled.end()
            if start is None and (len(stack) == 2 and kind in _ROUTED_ITEMS
                                  or len(stack) >= 3 and stack[-2] == "zone" and kind in _ZONE_FILL):
                start = match.start(), len(stack)
        elif match[0] == ")":
            if start is not None and len(stack) == start[1]:
                if stack[-1] in _ZONE_FILL or _object_uuid(content[start[0]:match.end()]) in generated:
                    digest.update(content[selection_start:start[0]].rstrip().encode())
                    selection_start = match.end()
                start = None
            stack.pop()
    if stack:
        raise ValueError(f"Unclosed board file: {path}")
    digest.update(content[selection_start:].rstrip().encode())
    return digest.hexdigest()


def _object_uuid(form):
    match = re.search(r'\((?:uuid|tstamp)\s+"?([0-9a-fA-F-]+)"?\)', form)
    return match[1] if match else None


def _via_width(via):
    try:
        return via.GetWidth(via.TopLayer())
    except TypeError:
        return via.GetWidth()


def _track_key(item):
    name = item.GetNetname()
    if isinstance(item, pcbnew.PCB_VIA):
        return ("via", name, tuple(item.GetPosition()), _via_width(item), item.GetDrillValue(),
                item.GetViaType(), (item.TopLayer(), item.BottomLayer()))
    ends = tuple(sorted((tuple(item.GetStart()), tuple(item.GetEnd()))))
    return ("segment", name, ends, item.GetWidth(), item.GetLayer())


def _install_tracks(transport, board, allowed_nets):
    seen = {_track_key(item) for item in board.GetTracks()}
    generated = set()
    duplicates = 0
    for item in transport.GetTracks():
        name = item.GetNetname()
        net = board.FindNet(name)
        if not name or net is None or (allowed_nets and name not in allowed_nets):
            raise ValueError(f"Unexpected net in imported SES copper: {name!r}")
        key = _track_key(item)
        if key in seen or (key[0] == "segment" and key[2][0] == key[2][1]):
            duplicates += 1
            continue
        if isinstance(item, pcbnew.PCB_VIA):
            span = (item.TopLayer(), item.BottomLayer())
            track = pcbnew.PCB_VIA(board)
            track.SetViaType(item.GetViaType())
            track.SetLayerPair(*span)
            track.SetPosition(item.GetPosition())
            track.SetDrill(item.GetDrillValue())
            track.SetWidth(_via_width(item))
        elif item.GetClass() == "PCB_TRACK":
            track = pcbnew.PCB_TRACK(board)
            track.SetStart(item.GetStart())
            track.SetEnd(item.GetEnd())
            track.SetLayer(item.GetLayer())
            track.SetWidth(item.GetWidth())
        else:
            raise ValueError(f"Unexpected copper object from SES: {item.GetClass()}")
        seen.add(key)
        board.Add(track)
        track.SetNet(net)
        generated.add(track.m_Uuid.AsString())
    return duplicates, generated


def _prune_dangling(board, generated):
    # Rebuild through KiCad after each batch, since a removed leaf may expose
    # another dangling endpoint. Original copper stays on the board.
    removed = []
    while True:
        if not board.BuildConnectivity():
            raise RuntimeError("KiCad could not build connectivity")
        connectivity = board.GetConnectivity()
        dangling = [track for track in board.GetTracks() if track.m_Uuid.AsString() in generated
                    and connectivity.TestTrackEndpointDangling(track, False)]
        if not dangling:
            return len(removed)
        for track in dangling:
            removed.append(track)
            board.RemoveNative(track)


def _refill(board):
    zones = board.Zones()
    if len(zones) and not pcbnew.ZONE_FILLER(board).Fill(zones):
        raise RuntimeError("KiCad zone refill failed")


def import_ses(board_path, ses_path, output_path, scratch):
    source = load_board(board_path)
    canonical_path = scratch / "protected.kicad_pcb"
    save_board(canonical_path, source)
    transport = load_board(board_path)
    _transport_refs(transport)
    retained = list(transport.GetTracks())
    for item in retained:
        transport.RemoveNative(item)
    if not pcbnew.ImportSpecctraSES(transport, str(ses_path)):
        raise RuntimeError(f"KiCad SES import returned false: {ses_path.name}")
    allowed_nets = ses_path.with_name("repair-nets.txt")
    names = set(allowed_nets.read_text(encoding="utf-8").splitlines()) if allowed_nets.is_file() else set()
    duplicates, generated = _install_tracks(transport, source, names)
    imported = len(list(source.GetTracks()))
    if any(zone.GetNetCode() > 0 and not zone.GetIsRuleArea() for zone in source.Zones()):
        _refill(source)
    dangling = _prune_dangling(source, generated)
    _refill(source)
    save_board(output_path, source)
    protected = _protected_digest(canonical_path)
    if _protected_digest(output_path, generated) != protected:
        raise RuntimeError("Protected KiCad board records changed during SES import or refill")
    reopened = load_board(output_path)
    copper = list(reopened.GetTracks())
    if len(copper) != imported - dangling:
        raise RuntimeError("Saved KiCad board copper count differs from the accepted import")
    vias = sum(isinstance(item, pcbnew.PCB_VIA) for item in copper)
    remaining = sorted(item.m_Uuid.AsString() for item in copper if item.m_Uuid.AsString() in generated)
    (scratch / "generated-copper.json").write_text(json.dumps(remaining) + "\n", encoding="utf-8")
    return {"tracks": len(copper) - vias, "vias": vias, "duplicates_pruned": duplicates,
            "dangling_pruned": dangling, "added_copper_items": len(generated) - dangling,
            "protected_geometry_sha256": protected}


def prune_report_dangling(board_path, evidence_path, drc_path, output_path, scratch):
    """Apply KiCad's residual dangling findings to generated copper in a copy."""
    report = json.loads(drc_path.read_text(encoding="utf-8"))
    violations = report["violations"]
    if not violations or any(item["type"] not in _DANGLING for item in violations):
        raise ValueError("Stub cleanup requires exclusively dangling-copper DRC findings")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    generated = set(json.loads(evidence_path.with_name("generated-copper.json").read_text(
        encoding="utf-8")))
    protected = evidence["protected_geometry_sha256"]
    if _protected_digest(board_path, generated) != protected:
        raise RuntimeError("Protected KiCad board records changed before stub cleanup")
    target_ids = {item["uuid"] for violation in violations for item in violation["items"]}
    if not target_ids or not target_ids <= generated:
        raise ValueError("The dangling-copper findings include protected input objects")
    board = load_board(board_path)
    targets = [track for track in board.GetTracks() if track.m_Uuid.AsString() in target_ids]
    if len(targets) != len(target_ids):
        raise RuntimeError("KiCad's dangling-copper UUIDs do not match the saved candidate")
    for track in targets:
        board.RemoveNative(track)
    additionally_pruned = _prune_dangling(board, generated)
    _refill(board)
    save_board(output_path, board)
    if _protected_digest(output_path, generated) != protected:
        raise RuntimeError("Protected KiCad board records changed during stub cleanup")
    reopened = load_board(output_path)
    copper = list(reopened.GetTracks())
    remaining = sorted(item.m_Uuid.AsString() for item in copper if item.m_Uuid.AsString() in generated)
    vias = sum(isinstance(item, pcbnew.PCB_VIA) for item in copper)
    (scratch / "generated-copper.json").write_text(json.dumps(remaining) + "\n", encoding="utf-8")
    return {**evidence, "tracks": len(copper) - vias, "vias": vias, "added_copper_items": len(remaining),
            "drc_stubs_pruned": evidence.get("drc_stubs_pruned", 0) + len(targets) + additionally_pruned}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("export", "import", "prune"))
    parser.add_argument("board", type=Path)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("data", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--drc", type=Path)
    parser.add_argument("--clearance-guard-um", type=int, default=0)
    args = parser.parse_args()
    if args.action == "export":
        report = export_dsn(args.board, args.artifact, args.drc, args.clearance_guard_um)
    elif args.action == "import":
        report = import_ses(args.board, args.artifact, args.out, args.data.parent)
    else:
        report = prune_report_dangling(args.board, args.artifact, args.drc, args.out, args.data.parent)
    args.data.write_text(json.dumps(report) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
