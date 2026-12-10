"""Reconcile fabrication plugin output against the staged KiCad project."""

import csv
import math
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from .footprint_fields import sync_symbol_fields


_STOCK_CODE = re.compile(r"C[1-9][0-9]*")
_CATALOG_PATH_CODE = re.compile(r"(?:^|[/_])(C[1-9][0-9]*)(?:\.html)?/?$", re.I)
_STOCK_FIELDS = {
    f"{supplier} {suffix}".casefold()
    for supplier in ("LCSC", "JLCPCB")
    for suffix in ("Part #", "Part", "PN", "P/N", "Part No.", "Part Number")
} | {"lcsc", "jlc"}
_BOM_HEADER = ("Designator", "Footprint", "Quantity", "Value", "LCSC Part #")
_BOM_COLUMNS = set(_BOM_HEADER)
_POSITION_COLUMNS = {"Designator", "Mid X", "Mid Y", "Rotation", "Layer"}
_PASSIVE_PACKAGE = re.compile(r"^(\w*_SMD:)?\w{1,4}_(\d+)_\d+Metric.*$")
_SELECTION_FIELDS = {"lcsc", "manufacturer", "mpn", "footprint"}


def _selection_manifest(parts):
    if parts is None:
        return {}
    if not isinstance(parts, dict) or set(parts) != {"parts"} or not isinstance(parts["parts"], dict):
        raise ValueError("The part manifest must contain one object named parts")
    selections = {}
    identities = {}
    for ref, selection in parts["parts"].items():
        if not isinstance(selection, dict) or not _SELECTION_FIELDS <= selection.keys() <= _SELECTION_FIELDS | {"source"}:
            raise ValueError(f"{ref}: a selection requires lcsc, manufacturer, mpn and exact footprint")
        if any(not isinstance(value, str) or not value.strip() for value in selection.values()):
            raise ValueError(f"{ref}: selection fields must be nonempty strings")
        selection = {name: value.strip() for name, value in selection.items()}
        code = selection["lcsc"].upper()
        if not _STOCK_CODE.fullmatch(code):
            raise ValueError(f"{ref}: malformed JLCPCB/LCSC part code {selection['lcsc']!r}")
        if "source" in selection:
            url = urlsplit(selection["source"])
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError(f"{ref}: source must be an absolute HTTPS catalog URL")
            if url.hostname.lower() in {"jlcpcb.com", "www.jlcpcb.com", "lcsc.com", "www.lcsc.com"}:
                listed = _CATALOG_PATH_CODE.search(url.path)
                if listed and listed[1].upper() != code:
                    raise ValueError(f"{ref}: source URL identifies {listed[1].upper()}, not {code}")
        identity = (selection["manufacturer"].casefold(), selection["mpn"].casefold())
        if identities.setdefault(code, identity) != identity:
            raise ValueError(f"{ref}: conflicting manufacturer or MPN for {code}")
        selections[ref] = {**selection, "lcsc": code}
    return selections


def _procurement(fields, selection, footprint, package):
    ids = set()
    mpns = set()
    makers = set()
    for origin in fields:
        for field, raw_value in origin.items():
            name, value = field.casefold(), raw_value.strip()
            if not value:
                continue
            code = value.upper()
            if name in _STOCK_FIELDS:
                if not _STOCK_CODE.fullmatch(code):
                    raise ValueError(f"malformed stock code {value!r} in {field}")
                ids.add(code)
            elif name == "mpn" and _STOCK_CODE.fullmatch(code):
                ids.add(code)
            elif name in {"mpn", "manufacturer part number"}:
                mpns.add(value.casefold())
            elif name == "manufacturer":
                makers.add(value.casefold())
    if len(ids) > 1:
        raise ValueError(f"conflicting stock codes in schematic or PCB fields: {', '.join(sorted(ids))}")
    if selection:
        if "package" in selection and selection["package"] != package:
            raise ValueError(f"selected package {selection['package']!r} differs from {package!r} ({footprint})")
        if "footprint" in selection and selection["footprint"] != footprint:
            raise ValueError(f"selected footprint {selection['footprint']!r} differs from {footprint!r}")
        if ids and selection["lcsc"] not in ids:
            raise ValueError(f"selected stock code {selection['lcsc']} conflicts with {next(iter(ids))}")
        if "mpn" in selection and mpns and mpns != {selection["mpn"].casefold()}:
            raise ValueError(f"selected MPN {selection['mpn']!r} conflicts with the KiCad fields")
        if "manufacturer" in selection and makers and makers != {selection["manufacturer"].casefold()}:
            raise ValueError(f"selected manufacturer {selection['manufacturer']!r} conflicts with the KiCad fields")
        return {**selection, "provenance": "explicit selection"}
    if not ids:
        raise ValueError("no explicit JLCPCB/LCSC part code in the schematic, PCB or selection manifest")
    return {"lcsc": ids.pop(), "provenance": "KiCad field"}


def _position_setting(fields, *names, default=""):
    return next((fields[name].strip() for name in names if name in fields), default)


def _finite(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("expected a finite number")
    return result


def _position(footprint, fields, aux_origin, pcb):
    """Convert native placement to the plugin's documented JLCPCB coordinates."""
    layer = {pcb.F_Cu: "top", pcb.B_Cu: "bottom"}.get(footprint.GetLayer())
    if not layer:
        raise ValueError("the footprint is missing its front or back copper side")
    configured_layer = _position_setting(fields, "FT Layer Override", "Layer Override", "LayerOverride")
    if configured_layer and configured_layer.lower() not in {layer, layer[0]}:
        raise ValueError(f"layer override {configured_layer!r} contradicts the native {layer} side")
    default_origin = "Anchor" if footprint.GetAttributes() & pcb.FP_SMD else "Center"
    origin = _position_setting(fields, "FT Origin", "Origin", default=default_origin).capitalize()
    if origin not in {"Anchor", "Center"}:
        raise ValueError("placement origin must be Anchor or Center")
    adjustment = _position_setting(fields, "FT Rotation Offset", "Rotation Offset", "RotOffset", default="0")
    offset = _position_setting(fields, "FT Position Offset", "Position Offset", "PosOffset", default="0,0")
    delta_x, delta_y = map(_finite, (offset or "0,0").split(","))
    angle = footprint.GetOrientationDegrees()
    cosine, sine = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    center_x, center_y = footprint.GetPosition()
    if origin == "Center":
        local = footprint
        if angle % 90:
            try:
                local = footprint.Duplicate(False)
            except TypeError:
                local = footprint.Duplicate()
            local = pcb.Cast_to_FOOTPRINT(local)
            local.SetOrientationDegrees(0)
        pads = list(local.Pads())
        if pads:
            box = pads[0].GetBoundingBox()
            for pad in pads[1:]:
                box.Merge(pad.GetBoundingBox())
            delta_cx, delta_cy = (local_offset - anchor
                                  for local_offset, anchor in zip(box.GetCenter(), local.GetPosition()))
            if angle % 90:
                delta_cx, delta_cy = (delta_cx * cosine + delta_cy * sine,
                                      -delta_cx * sine + delta_cy * cosine)
            center_x += delta_cx
            center_y += delta_cy
    if layer == "bottom":
        delta_y = -delta_y
    return {
        "x_mm": (center_x - aux_origin[0]) / 1_000_000 + delta_x * cosine - delta_y * sine,
        "y_mm": (aux_origin[1] - center_y) / 1_000_000 + delta_x * sine + delta_y * cosine,
        "rotation": ((180.0 - angle if layer == "bottom" else angle) + _finite(adjustment or "0")) % 360.0,
        "layer": layer,
    }


def prepare_assembly(board, components, parts, pcb, *, scope=None):
    """Resolve parts from the project and apply their canonical IDs to a staged PCB."""
    if scope is None:
        selections = _selection_manifest(parts)
    else:
        selections = {ref: {"package": group["package"], "lcsc": group["lcsc"]}
                      for group in scope["groups"] for ref in group["references"]}
    findings, expected_bom, expected_positions, excluded = [], {}, {}, {}
    stock_fields = []
    seen = set()
    aux_origin = board.GetDesignSettings().GetAuxOrigin()
    for fp in sorted(board.GetFootprints(), key=lambda item: item.GetReference()):
        ref = fp.GetReference()
        designator = ref.upper()
        if not ref.strip() or designator in seen:
            findings.append({"kind": "invalid_designator", "reference": ref})
            continue
        seen.add(designator)
        attrs = fp.GetAttributes()
        fields = {field.GetName(): field.GetText() for field in fp.GetFields()}
        component = components.get(ref)
        if component is None and not attrs & pcb.FP_BOARD_ONLY:
            findings.append({"kind": "missing_schematic_component", "reference": ref})
            continue
        footprint = fp.GetFPIDAsString()
        if component and (component.footprint != footprint or component.path != fp.GetPath().AsString()):
            findings.append({"kind": "footprint_identity_mismatch", "reference": ref,
                             "footprint": footprint, "schematic_footprint": component.footprint})
            continue
        board_only = bool(attrs & pcb.FP_BOARD_ONLY)
        dnp = (fp.IsDNP() or "dnp" in fields or fp.GetValue().upper() == "DNP"
               or bool(component and ("dnp" in component.properties or "dnp" in component.fields)))
        skip_bom = dnp or board_only or bool(attrs & pcb.FP_EXCLUDE_FROM_BOM)
        skip_pos = dnp or board_only or bool(attrs & pcb.FP_EXCLUDE_FROM_POS_FILES)
        if scope is not None:
            if designator not in selections:
                fp.SetAttributes(attrs | pcb.FP_EXCLUDE_FROM_BOM | pcb.FP_EXCLUDE_FROM_POS_FILES)
                excluded[designator] = {"bom": True, "positions": True, "outside_scope": True}
                continue
            layer = {pcb.F_Cu: "top", pcb.B_Cu: "bottom"}.get(fp.GetLayer())
            if layer != scope["side"]:
                findings.append({"kind": "selection_side_mismatch", "reference": ref,
                                 "detail": f"Requested {scope['side']} side, native placement is {layer}."})
            if skip_pos:
                findings.append({"kind": "selection_excluded_from_positions", "reference": ref})
        selected = designator if scope is not None else ref
        if skip_bom or skip_pos:
            excluded[designator] = {"bom": bool(skip_bom), "positions": bool(skip_pos),
                                    "dnp": bool(dnp), "board_only": board_only}
        if skip_bom and selected in selections:
            findings.append({"kind": "selection_excluded_from_bom", "reference": ref})
        if not skip_bom:
            pkg = _PASSIVE_PACKAGE.sub(r"\2", footprint.split(":", 1)[-1])
            try:
                selection = _procurement((fields, component.fields), selections.get(selected), footprint, pkg)
            except ValueError as exc:
                findings.append({"kind": "unresolved_part", "reference": ref, "detail": str(exc)})
            else:
                expected_bom[designator] = {**selection, "footprint": footprint,
                                            "package": pkg, "value": fp.GetValue()}
                stock_fields.append((fp, selection["lcsc"]))
        if not skip_pos:
            try:
                expected_positions[designator] = _position(fp, fields, aux_origin, pcb)
            except ValueError as exc:
                findings.append({"kind": "invalid_placement", "reference": ref, "detail": str(exc)})
        if dnp or board_only:
            # Some plugin versions only honor the board flags. Mirror the
            # qualified exclusions on the temporary export board.
            fp.SetAttributes(attrs | pcb.FP_EXCLUDE_FROM_BOM | pcb.FP_EXCLUDE_FROM_POS_FILES)

    board_references = {fp.GetReference() for fp in board.GetFootprints()}
    for ref in sorted(components.keys() - board_references):
        findings.append({"kind": "missing_pcb_footprint", "reference": ref})
    known = seen if scope is not None else board_references
    for ref in sorted(selections.keys() - known):
        findings.append({"kind": "unknown_selection_reference", "reference": ref})
    for fp, code in stock_fields:
        sync_symbol_fields(fp, SimpleNamespace(fields={"LCSC Part #": code}), pcb)
    return {
        "status": "incomplete" if findings else "complete",
        "expected_bom": expected_bom, "expected_positions": expected_positions,
        "excluded": excluded, "findings": findings,
        **({"scope": scope} if scope is not None else {}),
    }


def _csv_rows(path, columns, expected):
    path = Path(path)
    if not path.is_file() and not expected:
        return []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        table = csv.DictReader(stream, strict=True)
        if not table.fieldnames or len(table.fieldnames) != len(columns) or set(table.fieldnames) != columns:
            raise ValueError("unexpected CSV columns")
        rows = list(table)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError("CSV row length does not match the header")
    return rows


def read_assembly_bom(path, side):
    """Read an explicit assembly subset from a Toolkit-format BOM."""
    try:
        rows = _csv_rows(path, _BOM_COLUMNS, True)
    except csv.Error as exc:
        raise ValueError(f"Invalid assembly BOM: {exc}") from exc
    groups, seen = [], set()
    for number, row in enumerate(rows, start=2):
        refs = [ref.strip().upper() for ref in row["Designator"].split(",")]
        code = row["LCSC Part #"].strip().upper()
        if not all(refs) or len(refs) != len(set(refs)) or seen.intersection(refs):
            raise ValueError(f"Assembly BOM row {number} repeats a designator or has an empty one")
        if row["Quantity"].strip() != str(len(refs)):
            raise ValueError(f"Assembly BOM row {number} quantity must match its {len(refs)} designators")
        package, value = row["Footprint"].strip(), row["Value"].strip()
        if not package or not value or not _STOCK_CODE.fullmatch(code):
            raise ValueError(f"Assembly BOM row {number} needs a footprint, value and valid LCSC part code")
        groups.append({"references": refs, "package": package, "value": value, "lcsc": code})
        seen.update(refs)
    if not groups:
        raise ValueError("Assembly BOM must select at least one reference")
    return {"side": side, "groups": groups}


def verify_assembly(prepared, bom_path, positions_path, *, scoped_bom_path=None):
    """Check that the plugin preserved all selected parts and physical placements."""
    findings = list(prepared["findings"])
    covered = {"bom": set(), "positions": set()}
    bom_by_ref = {}
    counts = {}
    for table, path, columns, expected in (
        ("bom", bom_path, _BOM_COLUMNS, prepared["expected_bom"]),
        ("positions", positions_path, _POSITION_COLUMNS, prepared["expected_positions"]),
    ):
        try:
            rows = _csv_rows(path, columns, expected)
        except (ValueError, OSError, csv.Error) as exc:
            findings.append({"kind": "invalid_csv", "table": table, "detail": str(exc)})
            continue
        counts[table] = len(rows)
        for row_number, row in enumerate(rows, start=2):
            refs = [ref.strip() for ref in row["Designator"].split(",")]
            if table == "bom" and row["Quantity"] != str(len(refs)):
                findings.append({"kind": "quantity_mismatch", "row": row_number,
                                 "references": refs, "quantity": row["Quantity"]})
            if table == "positions" and len(refs) != 1:
                findings.append({"kind": "invalid_position_designator", "row": row_number})
            for ref in refs:
                if ref in covered[table]:
                    findings.append({"kind": "duplicate_designator", "table": table, "reference": ref})
                covered[table].add(ref)
                item = expected.get(ref)
                if item is None:
                    findings.append({"kind": "unexpected_designator", "table": table, "reference": ref})
                    continue
                if table == "bom":
                    bom_by_ref[ref] = row
                    if (row["LCSC Part #"] != item["lcsc"] or row["Footprint"] != item["package"]
                            or row["Value"].casefold() != item["value"].casefold()):
                        findings.append({"kind": "bom_identity_mismatch", "reference": ref,
                                         "expected": item, "actual": row})
                else:
                    try:
                        x_mm, y_mm, rotation = map(_finite, (row["Mid X"], row["Mid Y"], row["Rotation"]))
                        angular_error = (rotation - item["rotation"] + 180) % 360 - 180
                        valid = (row["Layer"] == item["layer"] and 0 <= rotation < 360
                                 and abs(x_mm - item["x_mm"]) <= 0.001 and abs(y_mm - item["y_mm"]) <= 0.001
                                 and abs(angular_error) <= 0.001)
                    except ValueError:
                        valid = False
                    if not valid:
                        findings.append({"kind": "position_mismatch", "reference": ref,
                                         "expected": item, "actual": row})
        for ref in sorted(expected.keys() - covered[table]):
            findings.append({"kind": "missing_designator", "table": table, "reference": ref})
    scope = prepared.get("scope")
    if scope is not None:
        required = {ref for group in scope["groups"] for ref in group["references"]}
        if covered["bom"] != required or covered["positions"] != required:
            findings.append({"kind": "assembly_scope_mismatch"})
    if not findings and scope is not None and scoped_bom_path is not None:
        with scoped_bom_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=_BOM_HEADER)
            writer.writeheader()
            for group in scope["groups"]:
                refs = group["references"]
                writer.writerow({**bom_by_ref[refs[0]], "Designator": ", ".join(refs),
                                 "Quantity": len(refs), "Value": group["value"]})
    return {
        "status": "incomplete" if findings else "complete",
        "findings": findings, "csv_rows": counts,
        "bom_designators": sorted(covered["bom"]), "placement_designators": sorted(covered["positions"]),
    }
