"""Straighten explicit generated track stretches on a checked project copy."""

from collections import Counter, defaultdict
from dataclasses import replace
import math
import re
import shutil
import time

import pcbnew as pcb

from ._router_board import _protected_digest, _refill, load_board, save_board
from .mechanical import MM
from .profile_workflow import profile_passes
from .project import check_project, copy_project, project_hashes, sha256, write_json
from .route_frames import (
    _ANGLE_TOLERANCE, _angle, _axis_error, _connected_ids, _exact_keys, _mixed_bends,
    _octiles, _paths, _rebuild, _simplify,
)
from .seed_open import Obstacles, Rules, _install, _mechanical
from .verification import verify


_LAYERS = {"F.Cu": pcb.F_Cu, "B.Cu": pcb.B_Cu}
_HASH = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
# Allow for rounding an octilinear corner to the integer KiCad grid.
_ROUNDING_NM = 3
_SUBSPAN_BUDGET = 384


def _uid(item):
    return item.m_Uuid.AsString()


def inspect_tracks(board, net):
    if not net or board.FindNet(net) is None:
        raise ValueError(f"No native net named {net!r}")
    rows = []
    for item in board.GetTracks():
        if item.GetNetname() != net:
            continue
        kind = {"PCB_TRACK": "track", "PCB_ARC": "arc", "PCB_VIA": "via"}.get(item.GetClass(), "other")
        rows.append({"uuid": _uid(item), "kind": kind, "layer": item.GetLayerName(),
                     "locked": item.IsLocked(),
                     "start_mm": [v / MM for v in item.GetStart()],
                     "end_mm": [v / MM for v in item.GetEnd()]})
        if kind in {"track", "arc"}:
            rows[-1]["width_mm"] = item.GetWidth() / MM
    return sorted(rows, key=lambda row: row["uuid"])


def _uuid_list(value):
    return (isinstance(value, list) and bool(value)
            and all(isinstance(uid, str) and _UUID.fullmatch(uid) for uid in value)
            and len(value) == len(set(value)))


def _validate(plan, source_sha256):
    if not _exact_keys(plan, ("provenance", "stretches")):
        raise ValueError("Straightening requires provenance and stretches")
    provenance = plan["provenance"]
    if (not _exact_keys(provenance, ("board_sha256", "generated_track_uuids", "source"))
            or not isinstance(provenance["board_sha256"], str) or not _HASH.fullmatch(provenance["board_sha256"])
            or not isinstance(provenance["source"], str) or not provenance["source"].strip()
            or not _uuid_list(provenance["generated_track_uuids"])):
        raise ValueError("Provide the source PCB SHA-256, a provenance description, and generated track UUIDs")
    if provenance["board_sha256"] != source_sha256:
        raise ValueError("Copper provenance does not match the source PCB SHA-256")
    stretches = plan["stretches"]
    if not isinstance(stretches, list) or not stretches:
        raise ValueError("Provide a nonempty array of named track stretches")
    generated = set(provenance["generated_track_uuids"])
    selected, names = set(), set()
    for row in stretches:
        if (not _exact_keys(row, ("name", "net", "layer", "track_uuids", "frames"), ("max_length_mm",))
                or any(not isinstance(row[key], str) or not row[key].strip() for key in ("name", "net", "layer"))
                or row["layer"] not in _LAYERS or not _uuid_list(row["track_uuids"])
                or not isinstance(row["frames"], list) or not 1 <= len(row["frames"]) <= 2):
            raise ValueError("Each stretch needs a name, exact net, copper layer, track UUIDs, and one or two frames")
        if "max_length_mm" in row:
            length = row["max_length_mm"]
            if type(length) not in (int, float) or not math.isfinite(length) or length <= 0:
                raise ValueError(f"{row['name']}: max_length_mm must be positive and finite")
        ids = set(row["track_uuids"])
        if ids - generated:
            raise ValueError(f"{row['name']}: UUIDs outside the generated-track inventory: {sorted(ids - generated)}")
        if ids & selected or row["name"] in names:
            raise ValueError("Use unique stretch names and disjoint UUID sets")
        selected.update(ids)
        names.add(row["name"])


def _walk(items):
    neighbours = defaultdict(list)
    for item in items:
        a, b = tuple(item.GetStart()), tuple(item.GetEnd())
        if a == b:
            return None
        neighbours[a].append(b)
        neighbours[b].append(a)
    ends = sorted(point for point, adjacent in neighbours.items() if len(adjacent) == 1)
    if len(ends) != 2 or any(len(adjacent) > 2 for adjacent in neighbours.values()):
        return None
    path = [ends[0]]
    while path[-1] != ends[1]:
        next_point = next(point for point in neighbours[path[-1]] if len(path) == 1 or point != path[-2])
        path.append(next_point)
    return tuple(path) if len(path) == len(items) + 1 else None


def _special_track(item, defaults):
    enabled = ("HasSolderMask", "GetTeardropsEnabled")
    overrides = ("GetLocalSolderMaskMargin", "GetLocalClearance")
    return (any(getattr(item, field, lambda: False)() for field in enabled)
            or any(getattr(item, field, lambda: None)() != getattr(defaults, field, lambda: None)()
                   for field in overrides))


def _eligible(board, row):
    inventory = {_uid(item): item for item in board.GetTracks()}
    selected = [inventory.get(uid) for uid in row["track_uuids"]]
    layer = _LAYERS[row["layer"]]
    defaults = pcb.PCB_TRACK(board)
    for uid, item in zip(row["track_uuids"], selected):
        if (item is None or item.GetClass() != "PCB_TRACK" or item.IsLocked() or _special_track(item, defaults)
                or item.GetNetname() != row["net"] or item.GetLayer() != layer):
            return None, {"reason": "ineligible_copper", "uuid": uid}
    width = selected[0].GetWidth()
    if any(item.GetWidth() != width for item in selected):
        return None, {"reason": "mixed_track_widths"}
    path = _walk(selected)
    if path is None:
        return None, {"reason": "not_one_open_chain"}
    return (selected, path, layer, width), None


def _shape(point):
    return pcb.VECTOR2I(*point)


def _outside_shapes(board, net, layer, excluded):
    pads = (pad for fp in board.GetFootprints() for pad in fp.Pads())
    return [(_uid(item), item.GetEffectiveShape(layer)) for item in (*pads, *board.GetTracks())
            if item.GetNetname() == net and _uid(item) not in excluded and item.IsOnLayer(layer)]


def _contacts(path, width, outside):
    edges = [pcb.SHAPE_SEGMENT(_shape(a), _shape(b), width) for a, b in zip(path, path[1:])]
    boxes = [edge.BBox() for edge in edges]
    ends = [pcb.SHAPE_CIRCLE(_shape(point), (width + 1) // 2) for point in (path[0], path[-1])]
    anchors = {}
    for uid, shape in outside:
        bounds = shape.BBox()
        hits = {index for index, edge in enumerate(edges)
                if bounds.Intersects(boxes[index]) and pcb.SHAPE.Collide(edge, shape, 0)}
        if not hits:
            continue
        endings = [index for index, end in enumerate(ends) if pcb.SHAPE.Collide(end, shape, 0)]
        edge_numbers = {0 if index == 0 else len(edges) - 1 for index in endings}
        interior = any(bounds.Intersects(end.BBox()) and pcb.SHAPE.Collide(end, shape, 0)
                       for end in (pcb.SHAPE_CIRCLE(_shape(point), (width + 1) // 2) for point in path[1:-1]))
        if not hits <= edge_numbers or interior:
            return None, uid
        anchors[uid] = endings
    return anchors, None


def _score(path, angles):
    edges = list(zip(path, path[1:]))
    length = sum(math.dist(a, b) for a, b in edges)
    off_axis = sum(math.dist(a, b) for a, b in edges if _axis_error(a, b, angles) > _ANGLE_TOLERANCE)
    return len(edges) - 1, off_axis, length


def _metrics(score):
    bends, off_axis, length = score
    return {"corners": bends, "planar_length_mm": length / MM, "frame_aligned_mm": (length - off_axis) / MM}


def _proposals(path, angles, old, limit):
    first, last = path[0], path[-1]
    templates = [(first, last), *(points for angle in angles for points in _octiles(first, last, angle))]
    if len(angles) == 2:
        templates.extend(_mixed_bends(first, last, angles))
        templates.extend(_mixed_bends(first, last, angles[::-1]))
    for candidate in sorted(_paths(templates, angles), key=lambda points: (_score(points, angles), points)):
        if candidate[0] != first or candidate[-1] != last:
            continue
        score = _score(candidate, angles)
        within_length = score[2] <= limit and score[2] <= old[2] + _ROUNDING_NM
        improved = (score[0], round(score[1] / _ROUNDING_NM), round(score[2] / _ROUNDING_NM)) < (
            old[0], round(old[1] / _ROUNDING_NM), round(old[2] / _ROUNDING_NM))
        if within_length and improved:
            yield candidate, score


def _subspan_suggestions(board, current, row, points, items, layer, width, angles, limit, deadline, edge_clearance):
    """Find explicit smaller scopes for a caller to resubmit after an anchor blocker."""
    by_edge = {frozenset((tuple(item.GetStart()), tuple(item.GetEnd()))): _uid(item) for item in items}
    ordered = [by_edge[frozenset((a, b))] for a, b in zip(points, points[1:])]
    spans = ((start, start + size) for size in range(len(ordered) - 1, 1, -1)
             for start in range(len(ordered) - size + 1))
    rules = Rules(current, board)
    obstacles = Obstacles(board, rules, pcb.FromMM(edge_clearance))
    dimensions = replace(rules.dimensions(row["net"]), track=width)
    shapes = _outside_shapes(board, row["net"], layer, ())
    hints = []
    for number, (start, stop) in enumerate(spans, 1):
        if number > _SUBSPAN_BUDGET or time.monotonic() >= deadline:
            break
        path = points[start:stop + 1]
        selected = ordered[start:stop]
        outside = [(uid, shape) for uid, shape in shapes if uid not in selected]
        contacts, witness = _contacts(path, width, outside)
        if witness:
            continue
        old = _score(_simplify(path), angles)
        for candidate, score in _proposals(path, angles, old, limit):
            if (not all(obstacles.segment(a, b, layer, row["net"], dimensions) for a, b in zip(candidate, candidate[1:]))
                    or _contacts(candidate, width, outside)[0] != contacts):
                continue
            hints.append((old[0] - score[0], old[2] - score[2], {
                "stretch": {**row, "name": f"{row['name']} subspan {start + 1}–{stop}", "track_uuids": selected},
                "anchors_mm": [[x / MM, y / MM] for x, y in (path[0], path[-1])],
                "before": _metrics(old), "geometric_after": _metrics(score),
            }))
            break
    hints.sort(key=lambda result: result[:2], reverse=True)
    return [hint for _, _, hint in hints[:6]]


def _stable_items(board, removed=()):
    return {_uid(item): item for item in (*board.GetTracks(), *(pad for fp in board.GetFootprints() for pad in fp.Pads()))
            if _uid(item) not in removed and item.GetNetCode() > 0}


def _components(board, retained):
    """Use native filled copper and stable item UUIDs to identify each component."""
    _rebuild(board)
    remaining = set(retained)
    groups = {}
    while remaining:
        uid = min(remaining)
        item = retained[uid]
        members = {member for member in _connected_ids(board, item) & retained.keys()
                   if retained[member].GetNetCode() == item.GetNetCode()}
        if not members <= remaining:
            raise RuntimeError(f"Inconsistent native copper connectivity on {item.GetNetname()!r}")
        groups.update(dict.fromkeys(members, uid))
        remaining.difference_update(members)
    return groups


def _prepare(path, board):
    _rebuild(board)
    _refill(board)
    save_board(path, board)
    return load_board(path)


def _native_gate(reference, checked):
    return (profile_passes(checked) and not checked["violations"] and not checked["parity"]
            and checked["unconnected"] == reference["unconnected"]
            and all(checked.get(key, {}).get("status", "complete") == "complete"
                    for key in ("critical", "routing_quality")))


def _connectivity_witness(item, prior, replacement):
    witness = {"uuid": _uid(item), "net": item.GetNetname(),
               "before_component": prior, "after_component": replacement}
    if item.GetClass() == "PAD":
        witness["pad"] = [item.GetParentFootprint().GetReference(), item.GetNumber()]
    return witness


def _try_stretch(current, out, number, row, angles, baseline, verify_board, brief, deadline, edge_clearance):
    before = load_board(current)
    resolved, blocked = _eligible(before, row)
    if blocked:
        return current, baseline, {"status": "blocked", **blocked}
    items, points, layer, width = resolved
    ids = set(row["track_uuids"])
    limit = row.get("max_length_mm", math.inf) * MM
    old = _score(_simplify(points), angles)
    old_contacts, witness = _contacts(points, width, _outside_shapes(before, row["net"], layer, ids))
    record = {"before": _metrics(old), "frame_angles_deg": list(angles),
              "anchors_mm": [[x / MM, y / MM] for x, y in (points[0], points[-1])], "attempts": []}
    if witness:
        suggestions = _subspan_suggestions(before, current, row, points, items, layer, width, angles,
                                           limit, deadline, edge_clearance)
        return current, baseline, {**record, "status": "blocked", "reason": "protected_junction",
                                   "uuid": witness, "suggested_stretches": suggestions}
    record["anchor_copper"] = old_contacts
    proposals = list(_proposals(points, angles, old, limit))
    if not proposals:
        if old[1] >= _ROUNDING_NM or old[2] > limit:
            return current, baseline, {**record, "status": "blocked", "reason": "frame_or_length_limit"}
        return current, baseline, {**record, "status": "unchanged", "reason": "no_improvement"}
    retained = _stable_items(before, ids)
    partition = _components(before, retained)
    expected = _protected_digest(current, ids)
    trial = None
    for index, (candidate, profile) in enumerate(proposals, 1):
        if time.monotonic() >= deadline:
            return current, baseline, {**record, "status": "blocked", "reason": "timeout"}
        if trial is None:
            trial = copy_project(current, out / f"stretch-{number:02d}")
        board = load_board(current)
        for item in list(board.GetTracks()):
            if _uid(item) in ids:
                board.RemoveNative(item)
        rules = Rules(current, board)
        dims = replace(rules.dimensions(row["net"]), track=width)
        obstacles = Obstacles(board, rules, pcb.FromMM(edge_clearance))
        attempt = {"geometry": _metrics(profile), "points_mm": [[x / MM, y / MM] for x, y in candidate]}
        record["attempts"].append(attempt)
        blocker = []

        def observe(witness, *_):
            kind, item, *_ = witness
            blocker.append({"kind": kind, "uuid": _uid(item) if item is not None else None})

        if not all(obstacles.segment(a, b, layer, row["net"], dims, observe)
                   for a, b in zip(candidate, candidate[1:])):
            attempt.update(reason="clearance_or_keepout", witness=blocker[0] if blocker else None)
            continue
        contacts, witness = _contacts(candidate, width, _outside_shapes(board, row["net"], layer, ()))
        if contacts != old_contacts:
            attempt.update(reason="changed_anchor_contact", uuid=witness)
            continue
        added = _install(board, obstacles, row["net"], [(*point, layer) for point in candidate], dims)
        saved = _prepare(trial, board)
        if _protected_digest(trial, set(added)) != expected:
            raise RuntimeError("Straightening changed a protected board record")
        check_dir = out / f"check-{number:02d}-{index:02d}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return current, baseline, {**record, "status": "blocked", "reason": "timeout"}
        try:
            checked = verify_board(trial, check_dir, remaining)
        except RuntimeError as error:
            if not any(message in str(error) for message in ("KiCad verification timed out", "No time left")):
                raise
            attempt.update(reason="native_timeout", check_directory=str(check_dir), detail=str(error))
            return current, baseline, {**record, "status": "blocked", "reason": "timeout"}
        compared = {uid: item for uid, item in _stable_items(saved, added).items() if uid in retained}
        if compared.keys() != retained.keys():
            raise RuntimeError("A retained copper endpoint disappeared after refill")
        new_partition = _components(saved, compared)
        changed = [uid for uid, group in partition.items() if new_partition[uid] != group]
        attempt["check"] = checked["report"]
        if changed:
            witnesses = sorted(changed, key=lambda uid: (retained[uid].GetClass() != "PAD", uid))
            attempt.update(reason="changed_native_connectivity", witnesses=[
                _connectivity_witness(retained[uid], partition[uid], new_partition[uid]) for uid in witnesses[:12]
            ])
            continue
        if not _native_gate(baseline, checked) or not _mechanical(saved, brief, check_dir / "mechanical.json"):
            attempt["reason"] = "native_admission"
            continue
        attempt["result"] = "accepted"
        return trial, checked, {**record, "status": "straightened", "after": _metrics(profile),
                                "removed_track_uuids": sorted(ids), "added_track_uuids": added,
                                "retained_component_count": len(set(partition.values())),
                                "protected_geometry_sha256": expected}
    return current, baseline, {**record, "status": "blocked", "reason": "no_checked_improvement"}


def straighten(source, out, *, plan, brief, kicad_cli, timeout, drc_timeout, edge_clearance):
    original = project_hashes(source)
    _validate(plan, original[source.name])
    published = copy_project(source, out / "project")
    before = copy_project(source, out / "baseline-project")
    for copied in (published, before):
        check_project(copied, original, include_board=True)
    board = load_board(before)
    if board.GetCopperLayerCount() != 2:
        raise ValueError("Straightening requires a two-layer project")
    footprints = {fp.GetReference(): fp for fp in board.GetFootprints()}
    angles = [tuple(dict.fromkeys(_angle(frame, index, footprints) for frame in row["frames"]))
              for index, row in enumerate(plan["stretches"])]
    board = _prepare(before, board)
    critical = (brief or {}).get("critical")
    quality = (brief or {}).get("routing_quality")

    def verify_board(path, output_dir, remaining):
        return verify(path, output_dir=output_dir, kicad_cli=kicad_cli, timeout=min(remaining, drc_timeout),
                      critical_checks=critical, routing_quality=quality)

    baseline = verify_board(before, out / "baseline", drc_timeout)
    mechanical = _mechanical(board, brief, out / "mechanical-baseline.json")
    current, checked = before, baseline
    deadline = time.monotonic() + timeout
    rows = []
    generated = set(plan["provenance"]["generated_track_uuids"])
    next_stretches = []
    for index, (row, frames) in enumerate(zip(plan["stretches"], angles), 1):
        if not _native_gate(baseline, baseline) or not mechanical:
            outcome = {"status": "blocked", "reason": "baseline_admission"}
        else:
            current, checked, outcome = _try_stretch(current, out, index, row, frames, checked,
                                                      verify_board, brief, deadline, edge_clearance)
        rows.append({**row, **outcome})
        if outcome["status"] == "straightened":
            generated.difference_update(outcome["removed_track_uuids"])
            generated.update(outcome["added_track_uuids"])
        next_stretches.append({**row, "track_uuids": outcome.get("added_track_uuids", row["track_uuids"])})

    check_project(source, original, include_board=True)
    temporary = published.with_suffix(".kicad_pcb.tmp")
    shutil.copyfile(current, temporary)
    temporary.replace(published)
    check_project(published, checked["hashes"]["project_files"], include_board=True)
    output_hash = sha256(published)
    successor = out / "next-plan.json"
    receipt = out / "straighten.json"
    details = plan["provenance"]["source"]
    if any(row["status"] == "straightened" for row in rows):
        details = f"{details} and {receipt}"
    write_json(successor, {"provenance": {"board_sha256": output_hash, "generated_track_uuids": sorted(generated),
                                         "source": details},
                           "stretches": next_stretches})
    counts = dict(Counter(row["status"] for row in rows))
    status = "complete" if not counts.get("blocked") and checked["status"] == "complete" else "incomplete"
    result = {"status": status, "board": str(published), "board_sha256": output_hash, "verification": checked,
              "remaining_opens": checked["unconnected"], "straightening": str(receipt), "next_plan": str(successor),
              "stretch_counts": counts}
    write_json(receipt, {**result, "provenance": plan["provenance"], "baseline": baseline, "stretches": rows})
    return result
