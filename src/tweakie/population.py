"""Populate a fresh two-layer KiCad board from a schematic and explicit outline."""

import json
import math
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .footprint_fields import sync_symbol_fields
from .project import check_project, copy_project, project_hashes, read_library_table, sha256, write_json
from .verification import verify


_MM = 1_000_000
_COORD_MAX = 2 ** 31 - 1
_VAR = re.compile(r'\$\{([A-Za-z_][A-Za-z_0-9]*)\}|\$\(([A-Za-z_][A-Za-z_0-9]*)\)')


@dataclass(frozen=True)
class Component:
    footprint: str
    value: str
    path: str
    fields: dict
    properties: dict


@dataclass(frozen=True)
class Pin:
    reference: str
    number: str
    function: str
    kind: str


def export_netlist(schematic, kicad_cli, output_dir, timeout=30):
    """Run KiCad's XML exporter and retain the original output and diagnostics."""
    schematic = schematic.resolve(strict=True)
    if schematic.suffix != ".kicad_sch":
        raise ValueError(f"Expected a KiCad schematic: {schematic}")
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    netlist = output_dir / "netlist.xml"
    log = output_dir / "netlist.log"
    if netlist.exists() or log.exists():
        raise ValueError(f"Netlist output already exists: {output_dir}")
    command = [str(kicad_cli), "sch", "export", "netlist", "--format", "kicadxml",
               "--output", str(netlist), str(schematic)]
    with log.open("wb") as stream:
        try:
            result = subprocess.run(command, cwd=schematic.parent, stdout=stream,
                                    stderr=subprocess.STDOUT, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"KiCad netlist export timed out. See {log}") from exc
    if result.returncode or not netlist.is_file():
        raise RuntimeError(f"KiCad netlist export failed with exit {result.returncode}. See {log}")
    return netlist


def _schematic_path(entry, reference):
    sheet = entry.find("sheetpath")
    hierarchy = sheet.get("tstamps") if sheet is not None else None
    symbols = (entry.findtext("tstamps") or "").split()
    if len(symbols) > 1:
        raise ValueError(f"{reference}: multi-unit component has more than one symbol UUID")
    if hierarchy is None or not hierarchy.startswith("/") or not symbols:
        raise ValueError(f"{reference}: expected one symbol UUID and a sheet UUID path")
    elements = hierarchy.strip("/").split("/") if hierarchy != "/" else []
    try:
        return "/" + "/".join(str(UUID(element)) for element in [*elements, symbols[0]])
    except ValueError as exc:
        raise ValueError(f"{reference}: invalid schematic UUID path") from exc


def read_netlist(path):
    """Return components by reference and physical pin assignments by net name."""
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"Invalid KiCad XML netlist: {path}") from exc
    if root.tag != "export" or root.find("components") is None or root.find("nets") is None:
        raise ValueError(f"Missing components or nets in KiCad XML netlist: {path}")
    components = {}
    seen_refs = set()
    paths = set()
    for entry in root.findall("components/comp"):
        ref = entry.get("ref", "")
        footprint = entry.findtext("footprint") or ""
        if not ref.strip() or ref.endswith("?") or ref.casefold() in seen_refs:
            raise ValueError(f"Missing, unannotated or duplicate schematic reference: {ref!r}")
        if len(footprint.split(":")) != 2 or not all(footprint.split(":")):
            raise ValueError(f"{ref}: expected an exact schematic footprint assignment, got {footprint!r}")
        schematic_path = _schematic_path(entry, ref)
        if schematic_path in paths:
            raise ValueError(f"{ref}: a schematic UUID path refers to multiple components: {schematic_path}")
        properties = {node.attrib["name"]: node.get("value", "") for node in entry.findall("property")}
        fields = {node.attrib["name"]: node.text or "" for node in entry.findall("fields/field")}
        if "exclude_from_board" in properties:
            raise ValueError(f"{ref}: the netlist contains a component marked for exclusion from the board")
        components[ref] = Component(footprint, entry.findtext("value", ""), schematic_path, fields, properties)
        seen_refs.add(ref.casefold())
        paths.add(schematic_path)
    if not components:
        raise ValueError(f"No board components in KiCad XML netlist: {path}")

    nets = {}
    assigned = {}
    for entry in root.findall("nets/net"):
        name = entry.get("name", "")
        if not name or name in nets:
            raise ValueError(f"Missing or duplicate schematic net name: {name!r}")
        pins = {}
        for node in entry.findall("node"):
            ref, number = node.get("ref", ""), node.get("pin", "")
            if ref not in components or not number:
                raise ValueError(f"Net {name!r} contains a missing or unassigned endpoint: {ref}.{number}")
            pin = Pin(ref, number, node.get("pinfunction", ""), node.get("pintype", ""))
            key = (ref, number)
            if key in assigned and assigned[key] != (name, pin):
                raise ValueError(f"Conflicting schematic net assignments for {ref}.{number}")
            assigned[key] = (name, pin)
            pins[key] = pin
        if not pins:
            raise ValueError(f"Schematic net {name!r} has no supported board endpoints")
        nets[name] = tuple(pins.values())
    if not nets:
        raise ValueError(f"No electrical nets in KiCad XML netlist: {path}")
    return components, nets


def _library_variables(config_dir, kicad_cli, stage, major):
    common = config_dir / "kicad_common.json"
    configured = json.loads(common.read_text(encoding="utf-8")) if common.is_file() else {}
    values = configured.get("environment", {}).get("vars") or {}
    variables = {name: value for name, value in values.items() if isinstance(value, str)}
    variables.update(os.environ)
    variables["KIPRJMOD"] = str(stage)

    prefix = kicad_cli.resolve().parent.parent
    stock = next((candidate for candidate in (
        prefix / "SharedSupport" / "footprints", prefix / "share" / "kicad" / "footprints",
        Path("/usr/share/kicad/footprints"), Path("/usr/local/share/kicad/footprints"),
    ) if candidate.is_dir()), None)
    if stock is not None:
        variables.setdefault(f"KICAD{major}_FOOTPRINT_DIR", str(stock))
    docs = Path(variables.get("KICAD_DOCUMENTS_HOME", Path.home() / "Documents" / "KiCad"))
    variables.setdefault(f"KICAD{major}_3RD_PARTY", str(docs / f"{major}.0" / "3rdparty"))
    return variables


def _lib_path(alias, row, table, variables):
    library_type = row.get("type")
    uri = row.get("uri")
    if ("disabled" in row or not isinstance(library_type, str) or library_type.lower() != "kicad"
            or not isinstance(uri, str) or not uri or row.get("options")):
        raise ValueError(f"{alias}: disabled or unsupported footprint library in {table}")

    def expand(match):
        name = match[1] or match[2]
        if name not in variables:
            raise ValueError(f"{alias}: unresolved KiCad library path variable {name}")
        return variables[name]

    expanded = uri
    seen = set()
    while _VAR.search(expanded):
        if expanded in seen or len(seen) == 16:
            raise ValueError(f"{alias}: cyclic KiCad library path in {table}")
        seen.add(expanded)
        expanded = _VAR.sub(expand, expanded)
    path = (table.parent / Path(expanded).expanduser()).resolve()
    if "://" in expanded or path.suffix != ".pretty" or not path.is_dir():
        raise ValueError(f"{alias}: expected an installed native .pretty library, got {expanded}")
    return path


def _footprint_tables(stage, kicad_cli, pcb):
    config_dir = Path(pcb.GetSettingsManager().GetUserSettingsPath())
    global_table = config_dir / "fp-lib-table"
    if not global_table.is_file():
        prefix = kicad_cli.resolve().parent.parent
        global_table = next((candidate for candidate in (
            prefix / "SharedSupport" / "template" / "fp-lib-table",
            prefix / "share" / "kicad" / "template" / "fp-lib-table",
        ) if candidate.is_file()), global_table)
    tables = {}
    for table in (global_table, stage / "fp-lib-table"):
        if table.is_file():
            tables.update({name: (row, table) for name, row in read_library_table(table).items()})
    major = pcb.GetBuildVersion().split(".", 1)[0]
    variables = _library_variables(config_dir, kicad_cli, stage, major)
    return tables, variables, (global_table, stage / "fp-lib-table")


def _footprint_sources(components, stage, kicad_cli, pcb):
    tables, variables, _ = _footprint_tables(stage, kicad_cli, pcb)
    sources = {}
    for component in components.values():
        footprint = component.footprint
        if footprint in sources:
            continue
        alias, item = footprint.split(":")
        if alias not in tables:
            raise ValueError(f"Footprint {footprint}: library alias is missing from the project and global tables")
        if not item or item in (".", "..") or "/" in item or "\\" in item:
            raise ValueError(f"Invalid native footprint name: {footprint}")
        row, table = tables[alias]
        library = _lib_path(alias, row, table, variables)
        source = library / f"{item}.kicad_mod"
        if not source.is_file():
            raise ValueError(f"Missing footprint {footprint}: {source}")
        sources[footprint] = source
    return sources


def _outline_rings(outline):
    if not isinstance(outline, dict) or set(outline) - {"outer", "cutouts"} or "outer" not in outline:
        raise ValueError("Outline needs an outer polygon and optional cutouts")
    holes = outline.get("cutouts", [])
    if not isinstance(holes, list):
        raise ValueError("Outline cutouts must be a list of polygons")
    rings = []
    for ring in [outline["outer"], *holes]:
        if not isinstance(ring, list):
            raise ValueError("Each outline polygon must be a list of [x_mm, y_mm] points")
        points = []
        for point in ring:
            if (not isinstance(point, list) or len(point) != 2 or
                    any(type(value) not in (int, float) or abs(value) > _COORD_MAX / _MM
                        or not math.isfinite(value) for value in point)):
                raise ValueError(f"Invalid outline coordinate in millimetres: {point!r}")
            points.append(tuple(round(value * _MM) for value in point))
        if len(points) > 1 and points[-1] == points[0]:
            points.pop()
        if len(points) < 3 or len(set(points)) != len(points):
            raise ValueError("Outline polygons need three or more distinct vertices")
        rings.append(points)
    return rings


def _add_outline(board, rings, pcb):
    contours = []
    for ring in rings:
        contour = pcb.SHAPE_LINE_CHAIN()
        for point in ring:
            contour.Append(pcb.VECTOR2I(*point))
        contour.SetClosed(True)
        polygon = pcb.SHAPE_POLY_SET()
        polygon.AddOutline(contour)
        if polygon.IsSelfIntersecting() or polygon.Area() <= 0:
            raise ValueError("An outline polygon self-intersects or has zero area")
        # Check each contour before KiCad combines its outlines and holes.
        if contours and (
            not contours[0].PointInside(contour.CPoint(0))
            or any(other.Intersects(contour) for other in contours)
            or any(other.PointInside(contour.CPoint(0)) or contour.PointInside(other.CPoint(0))
                   for other in contours[1:])
        ):
            raise ValueError("Cutouts must be separate, non-touching polygons inside the outline")
        contours.append(contour)
        for start, end in zip(ring, ring[1:] + ring[:1]):
            edge = pcb.PCB_SHAPE(board, pcb.SHAPE_T_SEGMENT)
            edge.SetLayer(pcb.Edge_Cuts)
            edge.SetStart(pcb.VECTOR2I(*start))
            edge.SetEnd(pcb.VECTOR2I(*end))
            board.Add(edge)
    outline = pcb.SHAPE_POLY_SET()
    if int(pcb.GetBuildVersion().split(".", 1)[0]) >= 10:
        closed = board.GetBoardPolygonOutlines(outline, False)
    else:
        closed = board.GetBoardPolygonOutlines(outline)
    if (not closed or outline.OutlineCount() != 1 or outline.HoleCount(0) != len(rings) - 1
            or outline.Area() <= 0):
        raise ValueError("The outline must enclose one board with closed, separate interior cutouts")


def _set_footprint(fp, ref, component, pcb):
    fp.SetFPIDAsString(component.footprint)
    fp.SetReference(ref)
    fp.SetValue(component.value)
    fp.SetPath(pcb.KIID_PATH(component.path))
    fp.SetSheetname(component.properties.get("Sheetname", ""))
    fp.SetSheetfile(component.properties.get("Sheetfile", ""))
    fp.SetAttributes(fp.GetAttributes() & ~(pcb.FP_BOARD_ONLY | pcb.FP_DNP | pcb.FP_EXCLUDE_FROM_BOM))
    fp.SetDNP("dnp" in component.properties)
    fp.SetExcludedFromBOM("exclude_from_bom" in component.properties)
    sync_symbol_fields(fp, component, pcb)


def _inventory(board):
    return {
        fp.GetReference(): {
            "footprint": fp.GetFPIDAsString(),
            "schematic_path": fp.GetPath().AsString(),
            "value": fp.GetValue(),
            "attributes": fp.GetAttributes(),
            "fields": {field.GetName(): field.GetText() for field in fp.GetFields()},
            "pads": sorted((pad.GetNumber(), pad.GetNetname(), pad.GetPinFunction(), pad.GetPinType())
                           for pad in fp.Pads()),
        }
        for fp in board.GetFootprints()
    }


def populate(schematic, outline, output_dir, *, kicad_cli, timeout=30):
    """Publish a parked board after preserving its native schematic identity."""
    import pcbnew as pcb

    schematic = schematic.resolve(strict=True)
    output_dir = output_dir.resolve()
    if schematic.suffix != ".kicad_sch":
        raise ValueError(f"Expected a schematic for fresh population: {schematic}")
    original = project_hashes(schematic)
    rings = _outline_rings(outline)
    staged = copy_project(schematic, output_dir / "project")
    check_project(staged, original, include_board=True)
    netlist = export_netlist(staged, kicad_cli, output_dir, timeout)
    components, nets = read_netlist(netlist)
    sources = _footprint_sources(components, staged.parent, kicad_cli, pcb)
    library_hashes = {footprint: sha256(source) for footprint, source in sources.items()}
    board_path = staged.with_suffix(".kicad_pcb")
    board = pcb.BOARD()
    board.SetFileName(str(board_path))
    board.SetCopperLayerCount(2)
    _add_outline(board, rings, pcb)
    write_json(output_dir / "outline.json", outline)

    by_ref = defaultdict(dict)
    for name, pins in nets.items():
        net = pcb.NETINFO_ITEM(board, name)
        board.Add(net)
        for pin in pins:
            by_ref[pin.reference][pin.number] = (net, pin)
    footprints = []
    for ref, component in sorted(components.items()):
        source = sources[component.footprint]
        fp = pcb.FootprintLoad(str(source.parent), source.stem)
        if fp is None:
            raise ValueError(f"{ref}: KiCad could not load {component.footprint}")
        fp.SetParent(board)
        _set_footprint(fp, ref, component, pcb)
        board.Add(fp)
        footprints.append(fp)
        bindings = by_ref.get(ref, {})
        seen = set()
        for pad in fp.Pads():
            number = pad.GetNumber()
            connection = bindings.get(number)
            if connection is not None:
                net, pin = connection
                pad.SetNet(net)
                pad.SetPinFunction(pin.function)
                pad.SetPinType(pin.kind)
                seen.add(number)
        if seen != bindings.keys():
            raise ValueError(f"{ref}: {component.footprint} lacks schematic pads {', '.join(sorted(bindings.keys() - seen))}")

    spacing = max(max(fp.GetBoundingBox(False, False).GetWidth(), fp.GetBoundingBox(False, False).GetHeight())
                  for fp in footprints) + 5 * _MM
    columns = math.isqrt(len(footprints) - 1) + 1
    x0 = max(x for x, _ in rings[0]) + spacing
    y0 = min(y for _, y in rings[0])
    for index, fp in enumerate(footprints):
        x, y = x0 + index % columns * spacing, y0 + index // columns * spacing
        if abs(x) > _COORD_MAX - spacing or abs(y) > _COORD_MAX - spacing:
            raise ValueError("The outline and parked footprints exceed KiCad's coordinate range")
        fp.SetPosition(pcb.VECTOR2I(x, y))
    expected = _inventory(board)
    if not board.BuildConnectivity() or not pcb.SaveBoard(str(board_path), board, True):
        raise RuntimeError(f"KiCad could not save the populated board: {board_path}")
    saved = pcb.LoadBoard(str(board_path))
    if saved is None or list(saved.GetTracks()) or _inventory(saved) != expected:
        raise RuntimeError("The saved board does not reproduce the component paths and pad bindings")
    check_project(board_path, original)
    check_project(schematic, original, include_board=True)
    if any(sha256(source) != library_hashes[footprint] for footprint, source in sources.items()):
        raise RuntimeError("A footprint library changed during population")
    verification = verify(board_path, kicad_cli=kicad_cli, output_dir=output_dir / "check",
                          timeout=timeout)
    findings = verification["findings"]["violations"]["by_type"]
    library_findings = findings.get("lib_footprint_issues", 0) + findings.get("lib_footprint_mismatch", 0)
    report_path = output_dir / "population.json"
    summary = {
        "status": "incomplete" if verification["parity"] or library_findings else "complete",
        "board": str(board_path),
        "population": str(report_path),
        "placement_state": "parked outside the outline",
        "components": len(components),
        "nets": len(nets),
        "schematic_endpoints": sum(len(pins) for pins in nets.values()),
        "assigned_physical_pads": sum(bool(pad.GetNetname()) for fp in saved.GetFootprints()
                                      for pad in fp.Pads()),
        "library_findings": library_findings,
        "netlist": str(netlist),
        "netlist_sha256": sha256(netlist),
        "verification": verification,
    }
    write_json(report_path, {
        **summary,
        "project_files": original,
        "libraries": {footprint: {"source": str(source), "sha256": library_hashes[footprint]}
                      for footprint, source in sources.items()},
        "inventory": expected,
    })
    return summary
