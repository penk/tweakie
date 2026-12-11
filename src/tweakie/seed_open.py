"""Find and natively check bounded local repairs for selected PCB opens."""

import heapq
import itertools
import json
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import pcbnew as pcb

from ._router_board import _protected_digest, _refill, load_board, save_board
from .mechanical import LAYERED_PADS, MM, POLYGON_ERROR, board_polygon, rings
from .placement import inspect
from .profile_workflow import profile_passes
from .project import check_project, copy_project, project_hashes, write_json
from .verification import verify


_LAYERS = (pcb.F_Cu, pcb.B_Cu)
_NEIGHBORS = tuple((x, y) for x, y in itertools.product((-1, 0, 1), repeat=2) if x or y)
_BUCKET = 2 * MM
_MARGIN = 5_000
_MAX_NODES = 120_000


@dataclass(frozen=True)
class Dimensions:
    track: int
    via: int
    drill: int
    clearance: int


class Rules:
    def __init__(self, path, board):
        self.board = board
        self.settings = board.GetDesignSettings()
        project = json.loads(path.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        self.classes = {item["name"]: item for item in project.get("net_settings", {}).get("classes", [])}
        self.cache = {}

    def dimensions(self, net):
        if net in self.cache:
            return self.cache[net]
        item = self.board.FindNet(net)
        name = item.GetNetClassName() if item is not None and net else "Default"
        default = self.classes.get("Default", {})
        if name != "Default" and name not in self.classes:
            raise ValueError(f"Native net class {name!r} for {net!r} has no explicit project settings")
        values = {**default, **self.classes.get(name, {})}
        settings = self.settings

        def dimension(key, fallback):
            value = values.get(key)
            return pcb.FromMM(value) if value is not None else fallback

        drill = max(settings.m_MinThroughDrill, dimension("via_drill", settings.GetCurrentViaDrill()))
        selected = Dimensions(
            max(settings.m_TrackMinWidth, dimension("track_width", settings.GetCurrentTrackWidth())),
            max(settings.m_ViasMinSize, drill + 2 * settings.m_ViasMinAnnularWidth,
                dimension("via_diameter", settings.GetCurrentViaSize())),
            drill, max(settings.m_MinClearance, dimension("clearance", settings.m_MinClearance)),
        )
        self.cache[net] = selected
        return selected


def _point(position):
    return pcb.VECTOR2I(*position)


def _cells(box):
    x, y = box.GetOrigin()
    right, bottom = box.GetEnd()
    for col in range(x // _BUCKET, right // _BUCKET + 1):
        for row in range(y // _BUCKET, bottom // _BUCKET + 1):
            yield col, row


class Obstacles:
    def __init__(self, board, rules, edge_clearance):
        self.board = board
        self.rules = rules
        self.copper = defaultdict(list)
        self.paste = defaultdict(list)
        self.holes = defaultdict(list)
        self.keepouts = defaultdict(list)
        self.edge_drawings = None
        self.outline, closed = board_polygon(board)
        if not closed:
            raise ValueError("Local repair requires a closed PCB outline")
        settings = rules.settings
        self.hole_gap = settings.m_HoleToHoleMin + _MARGIN
        self.edge_gap = max(settings.m_CopperEdgeClearance, edge_clearance) + _MARGIN
        for ring in rings(self.outline):
            for i in range(ring.SegmentCount()):
                shape = pcb.SHAPE_SEGMENT(ring.CSegment(i), 0)
                for layer in _LAYERS:
                    self._add(self.keepouts, (layer, "all"), shape, None, self.edge_gap,
                              ("edge_or_cutout", None, layer))
        for zone in board.Zones():
            if not zone.GetIsRuleArea():
                continue
            for key, blocked in (("track", zone.GetDoNotAllowTracks()), ("via", zone.GetDoNotAllowVias())):
                if blocked:
                    for layer in _LAYERS:
                        if zone.IsOnLayer(layer):
                            self._add(self.keepouts, (layer, key), pcb.SHAPE_POLY_SET(zone.Outline()), None, _MARGIN,
                                      ("rule_area", zone, layer))
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                net = pad.GetNetname()
                if pad.HasHole():
                    hole = pcb.SHAPE_POLY_SET()
                    pad.TransformHoleToPolygon(hole, 0, POLYGON_ERROR)
                    self._add(self.holes, (), hole, None, self.hole_gap, ("drill", pad, None))
                    for layer in _LAYERS:
                        self._add(self.keepouts, (layer, "all"), hole, net if net else None,
                                  settings.m_HoleClearance + _MARGIN, ("drill", pad, layer))
                if pad.GetAttribute() == pcb.PAD_ATTRIB_NPTH:
                    continue
                for layer, paste in ((pcb.F_Cu, pcb.F_Paste), (pcb.B_Cu, pcb.B_Paste)):
                    if pad.IsOnLayer(layer):
                        native = pad.GetEffectivePolygon(layer) if LAYERED_PADS else pad.GetEffectivePolygon()
                        polygon = pcb.SHAPE_POLY_SET(native)
                        self._add(self.copper, (layer,), polygon, net,
                                  max(rules.dimensions(net).clearance, pad.GetOwnClearance(layer)) + _MARGIN,
                                  ("pad", pad, layer))
                        if pad.IsOnLayer(paste):
                            self._add(self.paste, (), polygon, None, pcb.FromMM(.10), ("paste", pad, layer))
        for item in board.GetTracks():
            self.add_copper(item)

    @staticmethod
    def _add(index, key, shape, net, gap, witness):
        box = shape.BBox(gap)
        obstacle = (shape, net, gap, box, witness)
        for cell in _cells(box):
            index[key + cell].append(obstacle)

    def add_copper(self, item):
        net = item.GetNetname()
        via = isinstance(item, pcb.PCB_VIA)
        for layer in _LAYERS:
            if item.IsOnLayer(layer):
                self._add(self.copper, (layer,), item.GetEffectiveShape(layer), net,
                          max(self.rules.dimensions(net).clearance, item.GetOwnClearance(layer)) + _MARGIN,
                          ("via" if via else "copper", item, layer))
        if via:
            drill = pcb.SHAPE_CIRCLE(item.GetPosition(), (item.GetDrillValue() + 1) // 2)
            self._add(self.holes, (), drill, None, self.hole_gap, ("drill", item, None))

    @staticmethod
    def _clear(index, key, shape, net="", clearance=0, center=None, observe=None):
        box = shape.BBox(clearance)
        for cell in _cells(box):
            for item, name, gap, limit, witness in index.get(key + cell, ()):
                if (name is not None and name == net) or not box.Intersects(limit):
                    continue
                if (pcb.SHAPE.Collide(shape, item, max(gap, clearance))
                        or center is not None and isinstance(item, pcb.SHAPE_POLY_SET) and item.Contains(center)):
                    if observe is not None:
                        observe(witness, item.BBox(), shape)
                    return False
        return True

    def _legal(self, shape, layer, kind, net, dimensions, center, observe):
        return (self._clear(self.copper, (layer,), shape, net, dimensions.clearance + _MARGIN, observe=observe)
                and self._clear(self.keepouts, (layer, "all"), shape, net, center=center, observe=observe)
                and self._clear(self.keepouts, (layer, kind), shape, center=center, observe=observe))

    def segment(self, start, end, layer, net, dimensions, observe=None):
        last = _point(end)
        shape = pcb.SHAPE_SEGMENT(_point(start), last, dimensions.track)
        if not self.outline.Contains(last):
            if observe is not None:
                observe(("edge_or_cutout", None, layer), None, shape)
            return False
        return self._legal(shape, layer, "track", net, dimensions, last, observe)

    def via(self, loc, net, dimensions, prior_vias, observe=None):
        center = _point(loc)
        drill = pcb.SHAPE_CIRCLE(center, (dimensions.drill + 1) // 2)
        copper = pcb.SHAPE_CIRCLE(center, (dimensions.via + 1) // 2)
        if any(math.dist(loc, other) < dimensions.drill + self.hole_gap for other in prior_vias):
            return False
        return (self._clear(self.holes, (), drill, observe=observe)
                and self._clear(self.paste, (), copper, center=center, observe=observe)
                and all(self._legal(copper, layer, "via", net, dimensions, center, observe) for layer in _LAYERS))

    def edge_witness(self, sample):
        if self.edge_drawings is None:
            drawings = [*self.board.GetDrawings(),
                        *(draw for fp in self.board.GetFootprints() for draw in fp.GraphicalItems())]
            self.edge_drawings = [(draw, draw.GetEffectiveShape(pcb.Edge_Cuts)) for draw in drawings
                                  if draw.GetLayer() == pcb.Edge_Cuts]
        box = sample.BBox(self.edge_gap)
        for drawing, shape in self.edge_drawings:
            if shape is not None and box.Intersects(shape.BBox()) and pcb.SHAPE.Collide(sample, shape, self.edge_gap):
                return drawing, shape.BBox()
        return None, None


def _joining_moves(first, last):
    """Join arbitrary anchors to the grid with an orthogonal and a diagonal leg."""
    x, y = first
    dx, dy = last[0] - x, last[1] - y
    rise = min(abs(dx), abs(dy))
    if not rise or abs(dx) == abs(dy):
        yield (last,)
        return
    diagonal = (round(math.copysign(rise, dx)), round(math.copysign(rise, dy)))
    yield ((x + diagonal[0], y + diagonal[1]), last)
    yield ((last[0] - diagonal[0], last[1] - diagonal[1]), last)


def _route(obstacles, first, last, net, dimensions, step, deadline):
    start, start_layers = first
    goal, goal_layers = last
    box = tuple((min(a, b) - 7 * MM, max(a, b) + 7 * MM) for a, b in zip(start, goal))
    queue, best, previous = [], {}, {}
    sequence = itertools.count()

    def push(state, parent, distance, bend=None, vias=()):
        if distance >= best.get(state, math.inf):
            return
        best[state] = distance
        previous[state] = parent, bend
        heapq.heappush(queue, (distance + math.dist(state[:2], goal), next(sequence), distance, state, vias))

    def legal_moves(origin, target, layer):
        for moves in _joining_moves(origin, target):
            if all(obstacles.segment(a, b, layer, net, dimensions)
                   for a, b in zip((origin, *moves), moves)):
                yield moves

    for layer in start_layers:
        push((*start, layer), None, 0)
    expanded = 0
    while queue and expanded < _MAX_NODES and time.monotonic() < deadline:
        _, _, distance, current, vias = heapq.heappop(queue)
        if distance != best[current]:
            continue
        expanded += 1
        x, y, layer = current
        loc = x, y
        target = next(legal_moves(loc, goal, layer), None) if layer in goal_layers and math.dist(loc, goal) <= 1.5 * step else None
        if target is not None:
            path = [(*p, layer) for p in reversed(target)]
            while current is not None:
                path.append(current)
                current, bend = previous[current]
                if bend is not None:
                    path.append(bend)
            return _compact(reversed(path))
        grid_x, grid_y = round(x / step) * step, round(y / step) * step
        for dx, dy in _NEIGHBORS:
            end = grid_x + dx * step, grid_y + dy * step
            if end == loc or not all(low <= coordinate <= high for coordinate, (low, high) in zip(end, box)):
                continue
            state = *end, layer
            if distance + math.dist(loc, end) >= best.get(state, math.inf):
                continue
            for moves in legal_moves(loc, end, layer):
                length = sum(math.dist(a, b) for a, b in zip((loc, *moves), moves))
                push(state, current, distance + length, (*moves[0], layer) if len(moves) == 2 else None, vias)
        other = _LAYERS[1] if layer == _LAYERS[0] else _LAYERS[0]
        state = x, y, other
        if distance + 3 * MM < best.get(state, math.inf) and obstacles.via(loc, net, dimensions, vias):
            push(state, current, distance + 3 * MM, vias=(*vias, loc))
    return None


def _compact(path):
    simple = []
    for current in path:
        if simple and current == simple[-1]:
            continue
        if len(simple) >= 2:
            x, y, layer = current
            bx, by, before = simple[-1]
            ax, ay, earlier = simple[-2]
            if (layer == before == earlier and (bx - ax) * (y - by) == (by - ay) * (x - bx)
                    and (bx - ax) * (x - bx) + (by - ay) * (y - by) > 0):
                simple.pop()
        simple.append(current)
    return simple


def _install(board, obstacles, net, path, dimensions):
    result = []
    for first, last in zip(path, path[1:]):
        if first[2] == last[2]:
            item = pcb.PCB_TRACK(board)
            item.SetLayer(first[2])
            item.SetWidth(dimensions.track)
            item.SetStart(_point(first[:2]))
            item.SetEnd(_point(last[:2]))
        else:
            item = pcb.PCB_VIA(board)
            item.SetPosition(_point(first[:2]))
            item.SetViaType(pcb.VIATYPE_THROUGH)
            item.SetLayerPair(*_LAYERS)
            item.SetWidth(dimensions.via)
            item.SetDrill(dimensions.drill)
        board.Add(item)
        item.SetNet(board.FindNet(net))
        obstacles.add_copper(item)
        result.append(item.m_Uuid.AsString())
    return result


def _items(board):
    return {item.m_Uuid.AsString(): item for item in (
        *board.GetTracks(), *board.Zones(), *(pad for footprint in board.GetFootprints() for pad in footprint.Pads())
    )}


def _anchors(item):
    layers = tuple(layer for layer in _LAYERS if item.IsOnLayer(layer))
    if item.GetClass() in {"PCB_TRACK", "PCB_ARC"}:
        return [(tuple(point), layers) for point in (item.GetStart(), item.GetEnd())]
    if item.GetClass() in {"PAD", "PCB_PAD", "PCB_VIA"}:
        return [(tuple(item.GetPosition()), layers)]
    return []


def _terminal_access(item, obstacles, net, dimensions):
    probes = []
    hits = {}
    for origin, layers in _anchors(item):
        x, y = origin

        def observe(witness, box, sample):
            kind, native, layer = witness
            if kind == "edge_or_cutout":
                native, exact = obstacles.edge_witness(sample)
                if exact is not None:
                    box = exact
            uuid = native.m_Uuid.AsString() if native is not None else None
            layer = obstacles.board.GetLayerName(layer) if layer is not None else None
            key = kind, uuid, layer
            if box is None:
                depth = None
            else:
                dx = max(box.GetLeft() - x, x - box.GetRight(), 0)
                dy = max(box.GetTop() - y, y - box.GetBottom(), 0)
                depth = math.hypot(dx, dy) / MM
            previous = hits.get(key)
            if previous is not None and (depth is None or
                                         previous["bounds_distance_mm"] is not None
                                         and previous["bounds_distance_mm"] <= depth):
                return
            row = {"kind": kind, "layer": layer, "bounds_distance_mm": depth}
            if uuid is not None:
                row["uuid"] = uuid
            if native is not None and hasattr(native, "GetNetname"):
                row["net"] = native.GetNetname()
            if isinstance(native, pcb.PAD):
                row.update(footprint=native.GetParentFootprint().GetReference(), pad=native.GetNumber())
            hits[key] = row

        for layer in layers:
            track_exits, via_exits = [], []
            distances = (.60, .90, 1.30, 1.80, 2.40)
            for dx, dy in _NEIGHBORS:
                scale = MM / math.hypot(dx, dy)
                for length in distances:
                    end = x + round(length * scale * dx), y + round(length * scale * dy)
                    if not obstacles.segment(origin, end, layer, net, dimensions, observe):
                        continue
                    if isinstance(item, pcb.PAD) and item.HitTest(_point(end)):
                        continue
                    example = {"xy_mm": [v / MM for v in end], "span_mm": length}
                    track_exits.append(example)
                    if obstacles.via(end, net, dimensions, (), observe):
                        via_exits.append(example)
            probes.append({"origin_mm": [v / MM for v in origin],
                           "layer": obstacles.board.GetLayerName(layer),
                           "samples": len(_NEIGHBORS) * len(distances),
                           "track_exits": len(track_exits), "through_via_exits": len(via_exits),
                           "track_examples": track_exits[:3], "through_via_examples": via_exits[:3]})
    nearest = sorted(hits.values(), key=lambda row: (
        row["bounds_distance_mm"] is None, row["bounds_distance_mm"] or 0
    ))[:5]
    return {"status": "sampled_exit_available" if any(row["track_exits"] for row in probes) else "no_exit_in_sample",
            "probes": probes, "nearby_sample_blockers": nearest}


def _opens(verification, inventory):
    findings = json.loads(Path(verification["drc"]).read_text(encoding="utf-8"))["unconnected_items"]
    for finding in findings:
        endpoints = finding["items"]
        present = [inventory.get(endpoint["uuid"]) for endpoint in endpoints]
        names = {item.GetNetname() for item in present if item is not None and item.GetNetname()}
        yield next(iter(names)) if len(names) == 1 else None, endpoints, present


def _mechanical(board, brief, out):
    if brief is None:
        return True
    report = inspect(board, brief)
    write_json(out, report)
    return report["passes_geometry"] and report["passes_required_coverage"]


def _passing_critical(verification):
    if "critical" not in verification:
        return set()
    report = json.loads(Path(verification["critical"]["report"]).read_text(encoding="utf-8"))
    return {(section, item["name"]) for section, rows in (
        ("paths", report["paths"].values()), ("pairs", report["pairs"]), ("protection", report["protection"])
    ) for item in rows if item["status"] == "complete"}


def _passing_routing_quality(verification):
    if "routing_quality" not in verification:
        return set()
    report = json.loads(Path(verification["routing_quality"]["report"]).read_text(encoding="utf-8"))
    passed = {("branch", name) for name, branch in report["branches"].items() if branch["status"] == "complete"}
    if report.get("vias", {}).get("status") == "complete":
        passed.add(("max_vias", "board"))
    return passed


def _save_candidate(path, board, retained_digest, original, new_uuids):
    if not board.BuildConnectivity():
        raise RuntimeError("KiCad could not rebuild connectivity for local repair")
    _refill(board)
    save_board(path, board)
    if _protected_digest(path, new_uuids) != retained_digest:
        raise RuntimeError("Local repair changed protected copper, placement, outline or zone definitions")
    check_project(path, original)
    return load_board(path)


def seed_open(source, out, *, nets, brief, kicad_cli, timeout, drc_timeout, step, max_span, edge_clearance):
    original = project_hashes(source)
    starting = copy_project(source, out / "project")
    check_project(starting, original, include_board=True)
    board = load_board(starting)
    if board.GetCopperLayerCount() != 2:
        raise ValueError("Local repair currently requires a two-layer PCB")
    net_names = set(nets)
    unknown = {name for name in net_names if not name or board.FindNet(name) is None}
    if unknown:
        raise ValueError(f"Unknown native nets: {', '.join(sorted(unknown))}")
    critical = brief.get("critical") if brief is not None else None
    quality = brief.get("routing_quality") if brief is not None else None
    mechanical = _mechanical(board, brief, out / "mechanical-baseline.json")

    def verify_stage(path, name):
        return verify(path, kicad_cli=kicad_cli, output_dir=out / name,
                      timeout=drc_timeout, critical_checks=critical, routing_quality=quality)

    baseline = verify_stage(starting, "baseline")
    initial = _items(board)
    rows = list(_opens(baseline, initial))
    old_counts = Counter(net for net, _, _ in rows)
    accepted = {"board": str(starting), "verification": baseline}
    report = {"nets": sorted(net_names), "baseline": baseline, "proposed": [], "blocked": [],
              "admitted": False, "preserved_copper": len(list(board.GetTracks()))}
    if baseline["violations"] or baseline["parity"] or not mechanical or not profile_passes(baseline):
        report["detail"] = ("Input native fabrication profile findings need repair first" if not profile_passes(baseline)
                            else "Input KiCad violations, schematic parity or placement constraints need repair first")
    elif net_names & old_counts.keys():
        work = copy_project(starting, out / "trial")
        candidate = load_board(work)
        protected = out / "protected.kicad_pcb"
        save_board(protected, candidate)
        digest = _protected_digest(protected)
        protected.unlink()
        def retain(record, reason):
            report["blocked"].append({**record, "reason": reason})

        rules = Rules(work, candidate)
        obstacles = Obstacles(candidate, rules, pcb.FromMM(edge_clearance))
        requests = []
        for net, endpoints, items in _opens(baseline, _items(candidate)):
            if net not in net_names:
                continue
            record = {"net": net, "items": endpoints}
            if len(items) != 2 or any(item is None for item in items):
                retain(record, "Native witness has an unsupported endpoint")
                continue
            options = sorted(((math.dist(a[0], b[0]), a, b) for a, b in
                              itertools.product(*(_anchors(item) for item in items))), key=lambda item: item[0])
            if not options:
                retain(record, "Native witness is outside pad/track/arc/via repair coverage")
                continue
            requests.append((options[0][0], record, options, items))
        deadline = time.monotonic() + timeout
        added = set()
        for span, record, options, items in sorted(requests, key=lambda request: request[0]):
            record.update(direct_span_mm=span / MM)
            if span > max_span * MM:
                retain(record, "Native endpoints exceed the selected local span")
                continue
            net = record["net"]
            dimensions = rules.dimensions(net)
            result = None
            searched = time.monotonic() < deadline
            for _, first, last in options:
                if time.monotonic() >= deadline:
                    break
                for start, end in ((first, last), (last, first)):
                    result = _route(obstacles, start, end, net, dimensions, pcb.FromMM(step), deadline)
                    if result:
                        break
                if result:
                    break
            if not result:
                reason = "Search budget exhausted" if time.monotonic() >= deadline else "No checked local path"
                if searched:
                    record["terminal_access"] = [
                        {**endpoint, **_terminal_access(item, obstacles, net, dimensions)}
                        for endpoint, item in zip(record["items"], items)
                    ]
                retain(record, reason)
                continue
            received = _install(candidate, obstacles, net, result, dimensions)
            if received:
                added.update(received)
                report["proposed"].append({**record, "copper_uuids": received, "track_mm": dimensions.track / MM,
                                           "via_mm": dimensions.via / MM, "via_drill_mm": dimensions.drill / MM})
        if added:
            companion_hashes = {name: sha for name, sha in original.items() if name != source.name}
            saved = _save_candidate(work, candidate, digest, companion_hashes, added)
            native = verify_stage(work, "check")
            fresh_counts = Counter(net for net, _, _ in _opens(native, _items(saved)))
            mechanically_passed = _mechanical(saved, brief, out / "mechanical.json")
            critical_regressed = _passing_critical(baseline) - _passing_critical(native)
            quality_regressed = _passing_routing_quality(baseline) - _passing_routing_quality(native)
            improved = native["unconnected"] < baseline["unconnected"]
            monotonic = all(count <= old_counts[net] for net, count in fresh_counts.items())
            preserved_scope = all(fresh_counts[net] == count for net, count in old_counts.items() if net not in net_names)
            report["candidate"] = {"board": str(work), "verification": native,
                                   "opens_by_net": {name or "(unknown)": count for name, count in fresh_counts.items()},
                                   "regressed_critical": sorted(critical_regressed)}
            if quality is not None:
                report["candidate"]["regressed_routing_quality"] = sorted(quality_regressed)
            if (profile_passes(native) and not native["violations"] and not native["parity"] and improved and monotonic
                    and preserved_scope and mechanically_passed and not critical_regressed and not quality_regressed):
                accepted = {"board": str(work), "verification": native}
                report.update(admitted=True, added_copper_uuids=sorted(added), protected_geometry_sha256=digest)
            else:
                report["detail"] = "Trial did not pass the native and preservation admission checks"
    check_project(source, original, include_board=True)
    receipt = out / "seed-open.json"
    write_json(receipt, {**report, "accepted": accepted})
    status = accepted["verification"]["status"] if mechanical else "incomplete"
    return {**accepted, "status": status, "seed_open": str(receipt), "admitted": report["admitted"],
            "remaining_opens": accepted["verification"]["unconnected"]}
