"""Optional keyboard generation using the upstream kbplacer CLI."""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from . import _keyboard_runtime
from .footprint_fields import symbol_fields, sync_symbol_fields
from .project import project_hashes, sha256, write_json
from .verification import verify

_DEFAULT_FOOTPRINTS = {
    "switch": "Button_Switch_Keyboard:SW_Cherry_MX_1.00u_PCB",
    "diode": "Diode_SMD:D_SOD-123",
    "led": "LED_SMD:LED_SK6812MINI-E_3.2x2.8mm_P1.5mm_ReverseMount",
    "led_capacitor": "Capacitor_SMD:C_0402_1005Metric",
}


class _Parser(argparse.ArgumentParser):
    def error(self, detail):
        raise ValueError(detail)


def _timeout(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite duration")
    return seconds


def _coordinate(value):
    mm = float(value)
    if not math.isfinite(mm):
        raise argparse.ArgumentTypeError("must be a finite coordinate in millimetres")
    return mm


def _parser():
    parser = _Parser(prog="tweakie keyboard", description="Generate a KiCad keyboard project")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    rgb = commands.add_parser("rgb", help="Generate a switch matrix and per-key RGB chain")
    rgb.add_argument("layout", type=Path, help="Local VIA, matrix-annotated KLE, or QMK layout")
    rgb.add_argument("--out", type=Path, required=True, help="New run directory")
    rgb.add_argument("--name", help="Project name (defaults to the layout filename stem)")
    rgb.add_argument("--kicad-cli", help="KiCad 10 CLI (defaults to the matching installation)")
    rgb.add_argument("--footprints", type=Path, help="KiCad footprint library directory")
    for option in _DEFAULT_FOOTPRINTS:
        rgb.add_argument("--" + option.replace("_", "-") + "-footprint",
                         help="Footprint in library:name or /path/lib.pretty:name form")
    rgb.add_argument("--layout-offset", type=_coordinate, nargs=2, default=(20, 20),
                     metavar=("X_MM", "Y_MM"))
    rgb.add_argument("--led-offset", type=_coordinate, nargs=2, default=(0, -7),
                     metavar=("X_MM", "Y_MM"))
    rgb.add_argument("--capacitor-offset", type=_coordinate, nargs=2, default=(4, -7),
                     metavar=("X_MM", "Y_MM"))
    rgb.add_argument("--diode-offset", type=_coordinate, nargs=2, default=(5, 5),
                     metavar=("X_MM", "Y_MM"))
    rgb.add_argument("--timeout", type=_timeout, default=45,
                     help="Timeout in seconds for each upstream/native command")
    return parser


def _kicad_toolchain(pcbnew, requested):
    module = Path(pcbnew.__file__).resolve()
    app = next((p for p in module.parents if p.name == "Contents"
                and p.parent.suffix == ".app"), None)
    cli = requested or os.environ.get("KICAD_CLI")
    if not cli and app and (app / "MacOS" / "kicad-cli").is_file():
        cli = str(app / "MacOS" / "kicad-cli")
    resolved = shutil.which(cli or "kicad-cli")
    if not resolved:
        raise ValueError("KiCad CLI was not found. Pass --kicad-cli from the matching KiCad 10 installation.")
    cli_path = Path(resolved).resolve()
    result = subprocess.run([str(cli_path), "version"], capture_output=True, text=True,
                            timeout=10, check=True)
    version = result.stdout.strip()
    if not version.startswith("10.") or version != pcbnew.Version():
        raise ValueError(f"Keyboard generation requires matching KiCad 10 CLI and pcbnew. "
                         f"Found CLI {version}, pcbnew {pcbnew.Version()}.")
    return cli_path, version


def _footprint_inputs(args, cli_path):
    default = cli_path.parent.parent / "SharedSupport" / "footprints"
    library_root = args.footprints or Path(os.environ.get(
        "KICAD10_FOOTPRINT_DIR", default if default.is_dir() else "/usr/share/kicad/footprints"
    ))
    entries = {}
    libraries = {}
    for role, fallback in _DEFAULT_FOOTPRINTS.items():
        spec = getattr(args, role + "_footprint") or fallback
        left, colon, name = spec.rpartition(":")
        if not (left and colon and name) or Path(name).name != name or name in (".", ".."):
            raise ValueError(f"Expected library:name for {role} footprint: {spec}")
        directory = Path(left).expanduser() if left.endswith(".pretty") else library_root / (left + ".pretty")
        directory = directory.resolve()
        footprint = directory / (name + ".kicad_mod")
        if not footprint.is_file():
            raise ValueError(f"{role} footprint file is missing: {footprint}")
        if directory.stem in libraries and libraries[directory.stem] != directory:
            raise ValueError(f"Two footprint directories use the same library name: {directory.stem}")
        libraries[directory.stem] = directory
        entries[role] = {"argument": f"{directory}:{name}", "id": f"{directory.stem}:{name}",
                         "source": str(footprint), "sha256": sha256(footprint)}
    return entries, libraries


def _write_library_table(project, libraries):
    entries = [f"  (lib (name {json.dumps(name)})(type \"KiCad\")"
               f"(uri {json.dumps(str(path), ensure_ascii=False)})(options \"\")(descr \"\"))"
               for name, path in sorted(libraries.items())]
    (project / "fp-lib-table").write_text(
        "\n".join(["(fp_lib_table", "  (version 7)", *entries, ")", ""]), encoding="utf-8"
    )


def _run(command, cwd, log, timeout, *, env=None, acceptable=(0,)):
    try:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        log.write_bytes(error.output or b"")
        raise RuntimeError(f"Command reached its deadline. See {log}") from error
    log.write_bytes(result.stdout)
    if result.returncode not in acceptable:
        detail = result.stdout.decode("utf-8", "replace").splitlines()[-4:]
        raise RuntimeError(f"Command exited {result.returncode}. See {log}. " + "\n".join(detail))
    return result.returncode


def _generate(args, layout, board, footprints, out):
    def pair(values):
        return " ".join(map(str, values))

    command = [
        sys.executable, "-m", "kbplacer", "--layout", str(layout), "--pcb-file", str(board),
        "--create-pcb-file", "--create-sch-file", "--create-led-sch-file", "--create-led-pcb-elements",
        "--bundle-strategy", "hierarchical", "--no-stabilizers", "--build-board-outline",
        "--outline-delta", "2", "--layout-offset", pair(args.layout_offset),
        "--diode", f"D{{}} CUSTOM {pair(args.diode_offset)} 90 BACK",
        "--additional-elements", f"LED{{}} CUSTOM {pair(args.led_offset)} 0 BACK;"
                                 f"C{{}} CUSTOM {pair(args.capacitor_offset)} 0 BACK",
    ]
    for role, footprint in footprints.items():
        command.extend(["--" + role.replace("_", "-") + "-footprint", footprint["argument"]])
    with tempfile.TemporaryDirectory(prefix="tweakie-kbplacer-", dir=out) as root:
        env, provenance = _keyboard_runtime.prepare(Path(root))
        version_log = out / "kbplacer-version.log"
        _run([sys.executable, "-m", "kbplacer", "--version"], board.parent, version_log,
             args.timeout, env=env)
        if version_log.read_text(encoding="utf-8").strip() != _keyboard_runtime.VERSION:
            raise RuntimeError(f"Unexpected kbplacer version. See {version_log}")
        log = out / "kbplacer.log"
        _run(command, board.parent, log, args.timeout, env=env)
    return {**provenance, "version": _keyboard_runtime.VERSION, "command": command, "log": str(log)}


def _verify_rgb_netlist(footprints, nets):
    switches = {ref[2:].rstrip("abcdefghijklmnopqrstuvwxyz")
                for ref in footprints if ref.startswith("SW")}
    if not switches or any(not ref.isdecimal() for ref in switches):
        raise RuntimeError("Could not reconcile kbplacer switch annotations with RGB references")
    numbers = sorted(map(int, switches))
    leds = {ref for ref in footprints if ref.startswith("LED")}
    caps = {ref for ref in footprints if ref.startswith("C")}
    if leds != {f"LED{i}" for i in numbers} or caps != {f"C{i}" for i in numbers}:
        raise RuntimeError("Expected one LED and dedicated capacitor for each switch number")
    connections = [("LEDIN", [(f"LED{numbers[0]}", "2")]),
                   ("LEDOUT", [(f"LED{numbers[-1]}", "4")])]
    chain_nets = {"LEDIN", "LEDOUT", "VCC", "GND", None}
    for previous, following in zip(numbers, numbers[1:]):
        output = f"LED{previous}", "4"
        input_pad = f"LED{following}", "2"
        link = nets.get(output)
        if link in chain_nets or nets.get(input_pad) != link:
            raise RuntimeError(f"Unexpected RGB link from {output[0]} to {input_pad[0]}")
        chain_nets.add(link)
    for number in numbers:
        connections.extend([("GND", [(f"LED{number}", "1"), (f"C{number}", "2")]),
                            ("VCC", [(f"LED{number}", "3"), (f"C{number}", "1")])])
    for name, terminals in connections:
        if any(nets.get(terminal) != name for terminal in terminals):
            raise RuntimeError(f"Unexpected RGB rail or chain wiring for {name}: {terminals}")
    return {"switch_positions": len(numbers), "leds": len(leds), "capacitors": len(caps),
            "chain_links": len(numbers) - 1}


def _read_board(pcbnew, path):
    board = pcbnew.LoadBoard(str(path))
    if board is None:
        raise RuntimeError(f"KiCad could not reopen {path}")
    return board


def _bind_and_check(pcbnew, path, components, nets, footprints):
    board = _read_board(pcbnew, path)
    items = list(board.GetFootprints())
    by_ref = {item.GetReference(): item for item in items}
    if set(by_ref) != set(components) or len(by_ref) != len(items):
        raise RuntimeError("Generated PCB and schematic have different footprint references")
    pcb_nets = {}
    for ref, footprint in by_ref.items():
        if footprint.GetFPIDAsString() != components[ref].footprint:
            raise RuntimeError(f"Generated PCB and schematic disagree on {ref}'s library footprint")
        for pad in footprint.Pads():
            number, net = pad.GetNumber(), pad.GetNetname()
            if not number or not net:
                continue
            endpoint = ref, number
            if endpoint in pcb_nets and pcb_nets[endpoint] != net:
                raise RuntimeError(f"Repeated physical pads have different nets: {endpoint}")
            pcb_nets[endpoint] = net
    if pcb_nets != nets:
        mismatches = [f"{ref}.{pin}" for ref, pin in sorted(nets.keys() | pcb_nets.keys())
                      if nets.get((ref, pin)) != pcb_nets.get((ref, pin))]
        raise RuntimeError("Generated schematic and PCB endpoints differ: " + ", ".join(mismatches[:10]))
    counts = _verify_rgb_netlist(by_ref, nets)
    for ref, footprint in by_ref.items():
        if ref.startswith("LED") and footprint.GetFPIDAsString() != footprints["led"]["id"]:
            raise RuntimeError(f"Unexpected LED footprint for {ref}")
        if ref.startswith("C") and footprint.GetFPIDAsString() != footprints["led_capacitor"]["id"]:
            raise RuntimeError(f"Unexpected capacitor footprint for {ref}")
        footprint.SetPath(pcbnew.KIID_PATH(components[ref].path))
        sync_symbol_fields(footprint, components[ref], pcbnew)
    if not pcbnew.SaveBoard(str(path), board, True):
        raise RuntimeError(f"KiCad could not save schematic UUID links in {path}")
    saved = _read_board(pcbnew, path)
    reopened = list(saved.GetFootprints())
    paths = {f.GetReference(): f.GetPath().AsString() for f in reopened}
    if paths != {ref: component.path for ref, component in components.items()}:
        raise RuntimeError("KiCad did not retain the intended schematic UUID paths")
    field_count = 0
    for footprint in reopened:
        ref = footprint.GetReference()
        fields = {field.GetName(): field.GetText() for field in footprint.GetFields()}
        expected = symbol_fields(components[ref])
        mismatches = [name for name, value in expected.items() if fields.get(name, "") != value]
        if mismatches:
            raise RuntimeError(f"KiCad did not retain schematic fields on {ref}: {', '.join(mismatches)}")
        field_count += sum(bool(value) for value in expected.values())
    tracks = list(saved.GetTracks())
    vias = sum(isinstance(track, pcbnew.PCB_VIA) for track in tracks)
    return {**counts, "footprints": len(items), "numbered_endpoints": len(nets),
            "linked_footprints": len(paths), "matched_nonempty_symbol_fields": field_count,
            "tracks": len(tracks) - vias, "vias": vias}


def _erc(board, cli, out, timeout):
    schematic = board.with_suffix(".kicad_sch")
    report = out / "erc.json"
    log = out / "erc.log"
    command = [str(cli), "sch", "erc", "--severity-all", "--exit-code-violations",
               "--format", "json", "--output", str(report), str(schematic)]
    code = _run(command, board.parent, log, timeout, acceptable=(0, 5))
    findings = json.loads(report.read_text(encoding="utf-8"))
    counts = Counter(item.get("severity", "unknown") for sheet in findings["sheets"]
                     for item in sheet["violations"])
    if (code != 0) != bool(counts):
        raise RuntimeError(f"KiCad ERC exit code did not match its report: {report}")
    return {"status": "incomplete" if counts else "complete", "by_severity": dict(counts),
            "report": str(report), "log": str(log)}


def _rgb(args, out, report):
    try:
        import pcbnew
    except ImportError as error:
        raise ValueError("Run tweakie with the matching KiCad 10 pcbnew venv") from error
    from .population import export_netlist, read_netlist

    layout = args.layout.resolve(strict=True)
    if not layout.is_file():
        raise ValueError(f"Expected a local layout file: {layout}")
    name = args.name or layout.stem
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError(f"Expected one project filename stem: {name}")
    cli, version = _kicad_toolchain(pcbnew, args.kicad_cli)
    footprints, libraries = _footprint_inputs(args, cli)
    project = out / "project"
    project.mkdir()
    original_sha = sha256(layout)
    staged = out / ("layout" + layout.suffix)
    shutil.copyfile(layout, staged)
    board = project / (name + ".kicad_pcb")
    report.update({"layout": str(layout), "layout_sha256": original_sha, "kicad_version": version,
                   "footprints": footprints, "generation_status": "incomplete"})
    report["backend"] = _generate(args, staged, board, footprints, out)
    _write_library_table(project, libraries)
    netlist = export_netlist(board.with_suffix(".kicad_sch"), cli, out, timeout=args.timeout)
    components, nets = read_netlist(netlist)
    endpoints = {(pin.reference, pin.number): name for name, pins in nets.items() for pin in pins}
    report["inventory"] = _bind_and_check(pcbnew, board, components, endpoints, footprints)
    if sha256(layout) != original_sha:
        raise RuntimeError("Layout input changed during keyboard generation")
    report.update({"generation_status": "complete", "board": str(board), "netlist": str(netlist),
                   "project_files": project_hashes(board)})
    try:
        report["erc"] = _erc(board, cli, out, args.timeout)
    except (RuntimeError, ValueError, OSError, KeyError) as error:
        report["erc"] = {"status": "unmeasured", "detail": str(error)}
    try:
        report["verification"] = verify(board, kicad_cli=cli, output_dir=out / "check",
                                        timeout=args.timeout)
    except (RuntimeError, ValueError, OSError) as error:
        report["verification"] = {"status": "unmeasured", "detail": str(error)}
    report["status"] = ("complete" if report["verification"]["status"] == "complete"
                        and report["erc"]["status"] == "complete" else "incomplete")


def main(argv=None):
    out = None
    report = {}
    try:
        args = _parser().parse_args(argv)
        if sys.prefix == sys.base_prefix:
            raise ValueError("Run tweakie in a virtual environment using the KiCad Python interpreter")
        target = args.out.resolve()
        target.mkdir(parents=True, exist_ok=False)
        out = target
        report["report"] = str(out / "run.json")
        sys.stdout.flush()
        stdout = os.dup(1)
        try:
            os.dup2(2, 1)
            _rgb(args, out, report)
        finally:
            sys.stdout.flush()
            os.dup2(stdout, 1)
            os.close(stdout)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        report.update({"status": "error", "detail": str(error)})
    if out is not None:
        write_json(out / "run.json", report)
    print(json.dumps(report, indent=2))
    return {"complete": 0, "error": 1, "incomplete": 2}[report["status"]]
