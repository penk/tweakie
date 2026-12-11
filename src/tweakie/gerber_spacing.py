"""Measure physical copper-to-copper space on the exact fabrication artwork."""

import hashlib
import io
import json
import math
import re
import warnings
from itertools import groupby
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile


DEFAULT_SPACING_MM = 0.0889  # 3.5 mil; use the limit for the actual order.
_CURVE_ERROR_MM = 0.00002
_GAP_ERROR_MM = 4 * _CURVE_ERROR_MM
_EPSILON = 1e-8
_LAYER = re.compile(rb"(?:%TF\.FileFunction,|G04 #@! TF\.FileFunction,)([^*]+)\*")
_COPPER = re.compile(r"Copper,L([1-9]\d*),(Top|Inr|Bot)(?:,.*)?$")
_INNER_EXT = re.compile(r"\.g([1-9]\d*)$")
_AUX_PLOTS = {".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gko"}
_TOKEN = re.compile(r"\s*(G04[^*]*\*|%[^%]+%|[^%*]*\*)", re.DOTALL)
_EXTENDED = re.compile(
    r"(?:FS[LT]AX[1-7][1-7]Y[1-7][1-7]|MO(?:MM|IN)|LP[DC]|"
    r"ADD[1-9]\d+[A-Za-z_$\.][\w$\.\-]*(?:,[^*]*)?|T[FAOD][^*]*)\*"
)
_OPERATION = re.compile(r"(?:G0[123])?(?:X[+-]?\d+)?(?:Y[+-]?\d+)?"
                        r"(?:I[+-]?\d+)?(?:J[+-]?\d+)?D0[123]\*")
_ZERO = re.compile(r"[+-]?0(?:\.0+)?")
_LEGACY_ATTRIBUTE = re.compile(r"G04[ \t]+#@![ \t]+(T[AO]\.[^*]+|TD(?:\.[^*]+)?)\*")
_OBJECT_ATTRIBUTE = re.compile(r"%TO(\.[^*,]+)(?:,([^*]*))?\*%")
_DELETE_ATTRIBUTE = re.compile(r"%TD(\.[^*]+)?\*%")


def _limit(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Copper spacing must be a positive finite distance in mm")
    return value


def _copper_layers(archive, expected):
    files = archive.infolist()
    names = {entry.filename for entry in files}
    if (len(files) != len(names) or any(entry.is_dir() or not entry.file_size or
                                        PurePosixPath(entry.filename).name != entry.filename or
                                        "\\" in entry.filename for entry in files)):
        raise ValueError("Expected a flat Gerber ZIP with unique, nonempty files")
    job_functions = {}
    job_layers = set()
    jobs = [name for name in names if name.casefold().endswith(".gbrjob")]
    if len(jobs) > 1:
        raise ValueError("Gerber ZIP contains multiple job manifests")
    if jobs:
        job = json.loads(archive.read(jobs[0]))
        declared_count = job["GeneralSpecs"]["LayerNumber"]
        if type(declared_count) is not int or (expected is not None and declared_count != expected):
            raise ValueError("Gerber job layer count disagrees with the expected copper stack")
        expected = declared_count
        for item in job["FilesAttributes"]:
            name, function = item["Path"], item["FileFunction"]
            if name in job_functions:
                raise ValueError(f"Duplicate file declaration in Gerber job: {name}")
            job_functions[name] = function
            if function.split(",", 1)[0] == "Copper":
                if name not in names or item.get("FilePolarity", "Positive") != "Positive":
                    raise ValueError(f"Missing or negative copper layer in Gerber job: {name}")
                job_layers.add(name)

    layers = {}
    for name in sorted(names):
        data = archive.read(name)
        functions = set(match.decode("ascii") for match in _LAYER.findall(data))
        ext = PurePosixPath(name).suffix.casefold()
        prop_layer = {".gtl": (1, "Top"), ".gbl": (None, "Bot")}.get(ext)
        inner = _INNER_EXT.fullmatch(ext)
        if inner:
            prop_layer = int(inner[1]) + 1, "Inr"
        native = next(iter(functions), None)
        job_function = job_functions.get(name)
        is_copper = prop_layer is not None or name in job_layers or any(
            function.split(",", 1)[0] == "Copper" for function in functions
        )
        if not is_copper:
            # Arbitrary unsigned Gerber files could be copper omitted from a partial stack.
            looks_plotted = ext in {".ger", ".gbr", ".pho"} or bool(re.search(rb"%FS[ALTD]", data))
            if looks_plotted and ext not in _AUX_PLOTS and not (functions or job_function):
                raise ValueError(f"Unidentified Gerber plot: {name}")
            continue
        if len(functions) > 1 or (native and job_function and native != job_function):
            raise ValueError(f"Conflicting copper layer declarations: {name}")
        function = native or job_function
        match = _COPPER.fullmatch(function) if function else None
        if function and match is None:
            raise ValueError(f"Unrecognized copper layer declaration: {name}: {function}")
        index, side = (int(match[1]), match[2]) if match else prop_layer
        if prop_layer and (prop_layer[1] != side or prop_layer[0] not in {None, index}):
            raise ValueError(f"Copper file extension disagrees with the declared layer: {name}")
        if side == "Bot" and expected is None:
            expected = index
        if jobs and name not in job_layers:
            raise ValueError(f"Copper plot missing from the Gerber job manifest: {name}")
        key = (index, side)
        if key in layers:
            raise ValueError(f"Duplicate copper layer: {name} and {layers[key][0]}")
        layers[key] = (name, data)

    if expected is None:
        raise ValueError("Copper stack size is unknown; provide the expected layer count or an X2 or Gerber job declaration")
    if not 2 <= expected <= 32:
        raise ValueError(f"Unsupported copper layer count: {expected}")
    bottom = layers.pop((None, "Bot"), None)
    if bottom:
        if (expected, "Bot") in layers:
            raise ValueError("Duplicate bottom copper plots")
        layers[expected, "Bot"] = bottom
    stack = [(index, "Top" if index == 1 else "Bot" if index == expected else "Inr")
             for index in range(1, expected + 1)]
    if set(stack) != set(layers):
        raise ValueError(f"Incomplete or unexpected copper stack: expected {stack}, found {list(layers)}")
    return [(index, side, *layers[index, side]) for index, side in stack]


def _check_commands(artwork):
    """Reject commands our renderer cannot interpret before Gerbonara can skip them."""
    end = 0
    region = False
    layouts = units = 0
    for token in _TOKEN.finditer(artwork):
        command = token[1]
        if token.start() != end:
            raise ValueError(f"Malformed Gerber command near character {end}")
        end = token.end()
        if command == "M02*":
            if region or artwork[end:].strip() or layouts != 1 or units != 1:
                raise ValueError("Gerber needs one format and unit declaration, closed regions and a final M02")
            return
        if command.startswith(("%TF.FilePolarity,", "G04 #@! TF.FilePolarity,")):
            if not command.rstrip("%").endswith(",Positive*"):
                raise ValueError("Only positive copper images are supported")
        if command.startswith("G04"):
            continue
        if command.startswith("%AM"):
            statements = command[1:-2].split("*")
            if not command.endswith("*%") or len(statements) < 2 or not re.fullmatch(r"AM[\w$.+\-]+", statements[0]):
                raise ValueError("Malformed aperture macro")
            for primitive in statements[1:]:
                primitive = primitive.strip()
                if re.match(r"(?:0(?:\s|,|$)|\$\d+=)", primitive):
                    continue
                fields = primitive.split(",")
                if fields[0] == "1" and len(fields) == 5:
                    continue  # Circle with the optional rotation omitted.
                if fields[0] not in {"1", "4", "20", "21"} or not _ZERO.fullmatch(fields[-1]):
                    raise ValueError(f"Unsupported aperture macro primitive or rotation: {primitive[:80]}")
        elif command.startswith("%") and _EXTENDED.fullmatch(command[1:-1]):
            layouts += command.startswith("%FS")
            units += command.startswith("%MO")
            if region and command.startswith("%LP"):
                raise ValueError("Polarity change inside a Gerber region")
        elif command in {"G36*", "G37*"}:
            if region == (command == "G36*"):
                raise ValueError("Unbalanced Gerber region statements")
            region = command == "G36*"
        elif (command not in {"G01*", "G02*", "G03*", "G75*"} and
              re.fullmatch(r"D[1-9]\d+\*", command) is None and _OPERATION.fullmatch(command) is None):
            raise ValueError(f"Unsupported Gerber command: {command[:80]}")
    raise ValueError("Gerber is missing its final M02 command")


def _quad_segments(radius):
    if not math.isfinite(radius) or radius <= 0:
        raise ValueError(f"Nonpositive or nonfinite plotted radius: {radius}")
    angle = 2 * math.asin(math.sqrt(min(0.5, _CURVE_ERROR_MM / (2 * radius))))
    return max(8, math.ceil(math.pi / (4 * angle)))


def _arc_points(start, end, center, clockwise):
    radius = math.dist(start, center)
    if abs(radius - math.dist(end, center)) > _CURVE_ERROR_MM:
        raise ValueError("Gerber arc start and end radii disagree")
    begin = math.atan2(start[1] - center[1], start[0] - center[0])
    finish = math.atan2(end[1] - center[1], end[0] - center[0])
    direction = -1 if clockwise else 1
    span = ((finish - begin) * direction) % math.tau or math.tau
    count = max(2, math.ceil(4 * _quad_segments(radius) * span / math.tau))
    angles = (begin + direction * span * i / count for i in range(1, count))
    return [start, *((center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle))
                     for angle in angles), end]


def _shape(primitive):
    from gerbonara import graphic_primitives as gp
    from shapely.affinity import rotate
    from shapely.geometry import LineString, Point, Polygon, box

    if isinstance(primitive, gp.Circle):
        return Point(primitive.x, primitive.y).buffer(primitive.r, quad_segs=_quad_segments(primitive.r))
    if isinstance(primitive, gp.Rectangle):
        x, y = primitive.x, primitive.y
        w, h = primitive.w / 2, primitive.h / 2
        if min(w, h) <= 0:
            raise ValueError("Nonpositive aperture rectangle")
        return rotate(box(x-w, y-h, x+w, y+h), primitive.rotation, origin=(x, y), use_radians=True)
    if isinstance(primitive, (gp.Line, gp.Arc)):
        start, end = (primitive.x1, primitive.y1), (primitive.x2, primitive.y2)
        points = [start, end]
        if isinstance(primitive, gp.Arc):
            center = start[0] + primitive.cx, start[1] + primitive.cy
            points = _arc_points(start, end, center, primitive.clockwise)
        radius = primitive.width / 2
        return LineString(points).buffer(radius, quad_segs=_quad_segments(radius))
    if isinstance(primitive, gp.ArcPoly):
        points = []
        for start, end, arc in primitive.segments:
            if arc:
                clockwise, offset = arc
                center = start[0] + offset[0], start[1] + offset[1]
                points.extend(_arc_points(start, end, center, clockwise)[:-1])
            else:
                points.append(start)
        polygon = Polygon(points)
        if not polygon.is_valid or polygon.is_empty:
            raise ValueError("Invalid or unsupported Gerber contour (including cut-ins)")
        return polygon
    raise ValueError(f"Unsupported Gerber primitive: {type(primitive).__name__}")


def _object_attributes(artwork):
    """Snapshot X2 state at each plotted object instead of using mutable backend attrs."""
    current = {}
    region = False
    objects = []
    for token in _TOKEN.finditer(artwork):
        command = token[1]
        if command == "G36*":
            region = True
        elif command == "G37*":
            objects.append(("region", current.copy()))
            region = False
        elif not region and _OPERATION.fullmatch(command) and command.endswith(("D01*", "D03*")):
            objects.append(("draw" if command.endswith("D01*") else "flash", current.copy()))
        else:
            attr = _OBJECT_ATTRIBUTE.fullmatch(command)
            delete = _DELETE_ATTRIBUTE.fullmatch(command)
            if attr:
                current[attr[1]] = attr[2].split(",") if attr[2] else []
            elif delete:
                if delete[1] is None:
                    current.clear()
                else:
                    current.pop(delete[1], None)
    return objects


def _render(artwork, name, *, collect_tracks=False):
    from gerbonara.apertures import CircleAperture, PolygonAperture
    from gerbonara.graphic_objects import Arc, Flash, Line, Region
    from gerbonara.rs274x import GerberFile
    from gerbonara.utils import MM
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    from .same_net_spacing import track_from_object

    # KiCad's non-X2 export retains standardized legacy attributes as comments.
    # Decode those only for the renderer. The caller hashes the original bytes.
    def restore_attribute(match):
        legacy = _LEGACY_ATTRIBUTE.fullmatch(match[1])
        return match[0] if legacy is None else match[0].replace(match[1], f"%{legacy[1]}*%", 1)

    artwork = _TOKEN.sub(restore_attribute, artwork)
    _check_commands(artwork)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        gerber = GerberFile.from_string(artwork, filename=name)
        object_attrs = _object_attributes(artwork)
        if len(gerber.objects) != len(object_attrs):
            raise ValueError("Could not bind Gerber attribute snapshots to the rendered objects")
        for item, (operation, _) in zip(gerber.objects, object_attrs):
            expected = "region" if isinstance(item, Region) else "flash" if isinstance(item, Flash) else "draw"
            if operation != expected:
                raise ValueError("Rendered Gerber object order disagrees with attribute snapshots")
        copper = Polygon()
        features, tracks = [], []
        for dark, objects in groupby(enumerate(gerber.objects, 1), key=lambda entry: entry[1].polarity_dark):
            shapes = []
            for number, item in objects:
                if isinstance(item, Region):
                    if not item.outline or item.outline[0] != item.outline[-1]:
                        raise ValueError("Gerber region contour is not closed")
                elif isinstance(item, (Line, Arc)):
                    if not isinstance(item.aperture, CircleAperture) or item.aperture.hole_dia:
                        raise ValueError("Only solid circular apertures may be used for copper strokes")
                elif not isinstance(item, Flash):
                    raise ValueError(f"Unsupported Gerber object: {type(item).__name__}")
                elif isinstance(item.aperture, PolygonAperture) and item.aperture.rotation:
                    raise ValueError("Rotated standard polygon apertures are unsupported")
                # Clear primitives of a flashed aperture cut its local image. They do not erase other objects.
                image = Polygon()
                for ink, primitives in groupby(item.to_primitives(MM), key=lambda part: part.polarity_dark == dark):
                    geometry = unary_union([_shape(part) for part in primitives])
                    image = image.union(geometry) if ink else image.difference(geometry)
                if image.is_empty or not image.is_valid:
                    raise ValueError("Plotted aperture or region has empty or invalid geometry")
                shapes.append(image)
                if dark:
                    _, attrs = object_attrs[number - 1]
                    if collect_tracks:
                        track = track_from_object(item, number, image, attrs)
                        if track is not None:
                            tracks.append(track)
                    source = {"plot_object": number, "type": type(item).__name__}
                    source.update({name: attrs[key]
                                   for name, key in (("net_attribute", ".N"), ("pin_attribute", ".P"))
                                   if key in attrs})
                    features.append((image, source))
            group = unary_union(shapes)
            copper = copper.union(group) if dark else copper.difference(group)
    if not copper.is_valid or copper.is_empty or copper.geom_type not in {"Polygon", "MultiPolygon"}:
        raise ValueError("Final copper image has empty, invalid or unsupported geometry")
    return copper, features, len(gerber.objects), tracks


def _shortest_span(edge_a, edge_b, start_a, direction_a, length_a, start_b, direction_b, length_b):
    from shapely import shortest_line

    # Choose the middle of parallel overlap so a rectangular slot is measured away from its end corners.
    ax, ay = direction_a
    bx, by = direction_b
    if abs(ax * by - ay * bx) < _EPSILON:
        dx, dy = start_b[0] - start_a[0], start_b[1] - start_a[1]
        start = dx * ax + dy * ay
        end = start + length_b * (ax * bx + ay * by)
        low, high = max(0, min(start, end)), min(length_a, max(start, end))
        if high > low + _EPSILON:
            middle = (low + high) / 2
            x, y = start_a[0] + middle * ax, start_a[1] + middle * ay
            offset = (x - start_b[0]) * bx + (y - start_b[1]) * by
            return (x, y), (start_b[0] + offset * bx, start_b[1] + offset * by)
    return tuple(shortest_line(edge_a, edge_b).coords)


def _locally_closest(point, dx, dy, start, direction, length, previous, following):
    """Check both continuations of the boundary, including through a polygon vertex."""
    vx, vy = direction
    offset = (point[0] - start[0]) * vx + (point[1] - start[1]) * vy
    before = previous if offset <= _EPSILON else direction
    after = following if offset >= length - _EPSILON else direction
    return (before[0] * dx + before[1] * dy >= -_EPSILON and
            after[0] * dx + after[1] * dy <= _EPSILON)


def _measure(copper, features, limit):
    import numpy as np
    from shapely import STRtree, prepare, shortest_line
    from shapely.geometry import LineString, Point
    from shapely.geometry.polygon import orient

    prepare(copper)
    islands = [copper] if copper.geom_type == "Polygon" else list(copper.geoms)
    # Definite failures and borderline verdicts both block release. Borrow a very small margin for
    # curve chord error, compounded when the boundaries of two composited shapes are compared.
    search = limit + _GAP_ERROR_MM
    checks = {}

    def record(kind, span, groups, sources=None):
        start, end = span
        length = math.dist(start, end)
        if length > search:
            return
        if length > _EPSILON:
            dx, dy = end[0] - start[0], end[1] - start[1]
            # Endpoints lie on copper by definition. The open segment must be in actual void.
            fraction = min(0.01, _EPSILON / length)
            if copper.intersects(LineString([(start[0] + fraction * dx, start[1] + fraction * dy),
                                              (end[0] - fraction * dx, end[1] - fraction * dy)])):
                return
        middle = tuple((start[i] + end[i]) / 2 for i in range(2))
        key = (kind, groups, round(middle[0] / search), round(middle[1] / search))
        if key not in checks or length < checks[key]["_length"]:
            checks[key] = {
                "kind": kind,
                "status": "fail" if length + _GAP_ERROR_MM < limit else "unverified",
                "gap_mm": round(length, 7),
                "gap_mil": round(length / .0254, 5),
                "endpoints_mm": [[round(x, 6), round(y, 6)] for x, y in (start, end)],
                "_length": length,
            }
        if sources and abs(length - checks[key]["_length"]) <= _EPSILON:
            checks[key]["sources"] = sources

    island_index = STRtree(islands)
    for a, b in island_index.query(islands, predicate="dwithin", distance=search).T:
        if a < b:
            record("separate_copper", shortest_line(islands[a], islands[b]).coords, (int(a), int(b)))

    # Independent strokes can have a real nearby gap even if linked by a third feature elsewhere.
    # Keep only witnesses whose endpoints are on composite copper and whose interior is unobscured.
    feature_shapes = [shape for shape, _ in features]
    boundary = copper.boundary
    for a, b in STRtree(feature_shapes).query(feature_shapes, predicate="dwithin", distance=search).T:
        if a >= b or feature_shapes[a].intersects(feature_shapes[b]):
            continue
        span = shortest_line(feature_shapes[a], feature_shapes[b]).coords
        points = [Point(point) for point in span]
        if any(boundary.distance(point) > _EPSILON for point in points):
            continue
        groups = [int(island_index.query(point, predicate="dwithin", distance=_EPSILON)[0]) for point in points]
        kind = "plotted_feature_spacing" if groups[0] == groups[1] else "separate_copper"
        record(kind, span, tuple(sorted(set(groups))), [features[a][1], features[b][1]])

    for index, island in enumerate(islands):
        polygon = orient(island)
        starts, deltas, lengths, rings, indices, sizes, lines = [], [], [], [], [], [], []
        for ring_index, ring in enumerate((polygon.exterior, *polygon.interiors)):
            pairs = [(a, b) for a, b in zip(ring.coords, list(ring.coords)[1:]) if math.dist(a, b) > _EPSILON]
            for i, (start, end) in enumerate(pairs):
                length = math.dist(start, end)
                starts.append(start)
                deltas.append(((end[0] - start[0]) / length, (end[1] - start[1]) / length))
                lengths.append(length)
                rings.append(ring_index)
                indices.append(i)
                sizes.append(len(pairs))
                lines.append(LineString((start, end)))
        a, b = STRtree(lines).query(lines, predicate="dwithin", distance=search)
        direction, rings, indices, sizes = map(np.asarray, (deltas, rings, indices, sizes))
        difference = np.abs(indices[a] - indices[b])
        adjacent = (rings[a] == rings[b]) & ((difference <= 1) | (difference == sizes[a] - 1))
        # A reentrant corner has no nonlocal opposing walls. The notch metric measures exposed
        # spans between opposing boundaries while normal spacing also measures distinct islands.
        opposed = np.sum(direction[a] * direction[b], axis=1) < -_EPSILON
        eligible = (a < b) & ~adjacent & opposed
        for i, j in zip(a[eligible], b[eligible]):
            v, w = direction[i], direction[j]
            start, end = _shortest_span(lines[i], lines[j], starts[i], v, lengths[i], starts[j], w, lengths[j])
            dx, dy = end[0] - start[0], end[1] - start[1]
            # Each contour is oriented with copper on its left. Both sides must face this void.
            if v[0] * dy - v[1] * dx >= -_EPSILON or w[0] * dy - w[1] * dx <= _EPSILON:
                continue
            # A local corner gets closer all the way to its vertex. A real open notch has a
            # positive opposing gap that survives extending both walls beyond the chosen edges.
            left = _locally_closest(start, dx, dy, starts[i], v, lengths[i],
                                    direction[i - indices[i] + (indices[i] - 1) % sizes[i]],
                                    direction[i - indices[i] + (indices[i] + 1) % sizes[i]])
            right = _locally_closest(end, -dx, -dy, starts[j], w, lengths[j],
                                     direction[j - indices[j] + (indices[j] - 1) % sizes[j]],
                                     direction[j - indices[j] + (indices[j] + 1) % sizes[j]])
            if left and right:
                record("connected_copper_notch", (start, end), (index,))

    findings = sorted(checks.values(), key=lambda item: (item["_length"], item["endpoints_mm"]))
    for finding in findings:
        del finding["_length"]
    return len(islands), findings


def _combined_status(values, issues=()):
    states = set(values)
    if "fail" in states:
        return "fail"
    return "pass" if states == {"pass"} and not issues else "unverified"


def _read_archive(path, expected_layers):
    data = path.read_bytes()
    with ZipFile(io.BytesIO(data)) as zip_file:
        layers = _copper_layers(zip_file, expected_layers)
    return hashlib.sha256(data).hexdigest(), layers


def _reference_tracks(copper, tracks, reference):
    from .same_net_spacing import apply_net_reference

    ref_name, ref_artwork = reference
    ref_copper, _, _, ref_tracks = _render(ref_artwork.decode("utf-8-sig"), ref_name,
                                            collect_tracks=True)
    return apply_net_reference(copper, tracks, ref_copper, ref_tracks)


def check_copper_archive(archive, *, min_spacing_mm=DEFAULT_SPACING_MM, expected_layers=None,
                         layer_spacing_mm=None, same_net_track_spacing_mm=None, net_reference_archive=None):
    """Check all plotted copper and, when selected, same-net straight track spacing."""
    from .project import sha256
    from .same_net_spacing import check_same_net_spacing

    limit = _limit(min_spacing_mm)
    layer_limits = dict(layer_spacing_mm or {})
    if any(type(index) is not int or not 1 <= index <= 32 for index in layer_limits):
        raise ValueError("Copper layer spacing overrides use 1-based layer ordinals")
    layer_limits = {index: _limit(spacing) for index, spacing in layer_limits.items()}
    if expected_layers is not None and (type(expected_layers) is not int or not 2 <= expected_layers <= 32):
        raise ValueError("Expected copper layers must be an integer from 2 through 32")
    check_tracks = same_net_track_spacing_mm is not None
    if check_tracks:
        same_net_track_spacing_mm = _limit(same_net_track_spacing_mm)
    elif net_reference_archive is not None:
        raise ValueError("A net reference requires the same-net track spacing check")

    path = Path(archive)
    report = {"status": "unverified", "archive_sha256": None,
              "minimum_spacing_mm": limit, "minimum_spacing_mil": round(limit / .0254, 9),
              "curve_spacing_uncertainty_mm": _GAP_ERROR_MM,
              "coordinate_system": "Gerber artwork millimeters, x right and y up",
              "copper_layers": None, "measured_layers": 0, "layers": [], "issues": []}
    if check_tracks:
        report["same_net_track_spacing"] = {
            "status": "unverified", "minimum_spacing_mm": same_net_track_spacing_mm,
        }

    archive_errors = (OSError, RuntimeError, BadZipFile, KeyError, TypeError, ValueError)
    try:
        # Keep the byte hash even when stack validation rejects the artwork.
        data = path.read_bytes()
        report["archive_sha256"] = hashlib.sha256(data).hexdigest()
        with ZipFile(io.BytesIO(data)) as zip_file:
            layers = _copper_layers(zip_file, expected_layers)
        report["copper_layers"] = len(layers)
        if layer_limits and max(layer_limits) > len(layers):
            raise ValueError("Copper layer spacing override lies outside the artwork stack")
    except archive_errors as exc:
        report["issues"].append(f"Gerber archive coverage is unverified: {exc}")
        return report

    references = {}
    if net_reference_archive is not None:
        reference_path = Path(net_reference_archive)
        try:
            digest, reference_layers = _read_archive(reference_path, len(layers))
            references = {index: (name, artwork) for index, _, name, artwork in reference_layers}
            report["same_net_track_spacing"]["net_reference_sha256"] = digest
        except archive_errors as exc:
            report["issues"].append(f"Net reference archive coverage is unverified: {exc}")
    try:
        import gerbonara
        import shapely
    except (ImportError, OSError) as exc:
        report["issues"].append(f"Copper geometry backend unavailable; install tweakie[fabrication]: {exc}")
        return report
    if shapely.geos_version < (3, 10, 0):
        report["issues"].append("Copper geometry backend requires GEOS 3.10 or later")
        return report

    geometry_errors = (ArithmeticError, AttributeError, IndexError, KeyError, NotImplementedError,
                       SyntaxError, TypeError, ValueError, Warning, shapely.errors.ShapelyError)
    for index, side, name, artwork in layers:
        layer = {"index": index, "side": side, "file": name, "status": "unverified",
                 "file_sha256": hashlib.sha256(artwork).hexdigest()}
        layer_limit = layer_limits.get(index, limit)
        if layer_spacing_mm is not None:
            layer["minimum_spacing_mm"] = layer_limit
        if check_tracks:
            layer["same_net_track_spacing"] = {"status": "unverified"}
        report["layers"].append(layer)
        try:
            copper, features, objects, tracks = _render(artwork.decode("utf-8-sig"), name,
                                                        collect_tracks=check_tracks)
            islands, findings = _measure(copper, features, layer_limit)
        except geometry_errors as exc:
            layer["detail"] = str(exc)
            report["issues"].append(f"Copper layer {index} ({name}) was not measurable: {exc}")
            continue
        general = _combined_status(item["status"] for item in findings) if findings else "pass"
        layer.update(plot_objects=objects, connected_shapes=islands, findings=findings, status=general)
        report["measured_layers"] += 1
        if not check_tracks:
            continue
        layer["general_spacing_status"] = general
        try:
            direct = sum(track.net is not None for track in tracks)
            if index in references:
                tracks = _reference_tracks(copper, tracks, references[index])
            same_net = check_same_net_spacing(copper, tracks, same_net_track_spacing_mm)
            same_net.update(direct_net_labels=direct,
                            companion_net_labels=sum(track.net is not None for track in tracks) - direct)
            if index in references:
                ref_name, ref_artwork = references[index]
                same_net["net_reference_layer"] = {"file": ref_name,
                                                   "file_sha256": hashlib.sha256(ref_artwork).hexdigest()}
        except geometry_errors as exc:
            same_net = {"status": "unverified", "detail": str(exc)}
            report["issues"].append(f"Same-net track spacing on layer {index} ({name}) is unverified: {exc}")
        layer["same_net_track_spacing"] = same_net
        layer["status"] = _combined_status((general, same_net["status"]))

    zipped = [(path, report["archive_sha256"], "Gerber archive")]
    if references:
        zipped.append((reference_path, report["same_net_track_spacing"]["net_reference_sha256"],
                       "Net reference archive"))
    for source, digest, label in zipped:
        try:
            if sha256(source) != digest:
                report["issues"].append(f"{label} changed while checking copper")
        except OSError as exc:
            report["issues"].append(f"Could not re-read the checked {label.lower()}: {exc}")
    report["status"] = _combined_status((layer["status"] for layer in report["layers"]), report["issues"])
    if check_tracks:
        report["same_net_track_spacing"]["status"] = _combined_status(
            (layer["same_net_track_spacing"]["status"] for layer in report["layers"]), report["issues"])
    return report
