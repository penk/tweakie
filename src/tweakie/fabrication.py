"""Verify a KiCad project and run the installed Fabrication Toolkit CLI."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .gerber_spacing import check_copper_archive
from .population import export_netlist, read_netlist
from .profile_workflow import copper_options, profile_passes, selected_profile
from .project import check_project, copy_project, project_hashes, sha256, write_json
from .verification import verify


_PACKAGE = "com_github_bennymeg_JLC-Plugin-for-KiCad"
_ARCHIVE_LAYERS = {"gtl", "gbl", "gts", "gbs", "gm1"}
_ASSEMBLY_OUTPUTS = ("bom.csv", "positions.csv", "designators.csv")
_MASK_KEYS = {
    "m_SolderMaskMinWidth": "solder_mask_min_width",
    "m_SolderMaskToCopperClearance": "solder_mask_to_copper_clearance",
    "m_SolderMaskExpansion": "pad_to_mask_clearance",
}


def _plugin_path(pcb, explicit):
    settings = Path(pcb.GetSettingsManager().GetUserSettingsPath())
    match = re.match(r"(\d+)\.", pcb.GetBuildVersion())
    if not match:
        raise ValueError(f"Unrecognized KiCad runtime version: {pcb.GetBuildVersion()}")
    version = settings.name if re.fullmatch(r"\d+\.\d+", settings.name) else f"{match[1]}.0"
    documents = Path(os.environ.get("KICAD_DOCUMENTS_HOME", Path.home() / "Documents" / "KiCad"))
    env_addons = os.environ.get(f"KICAD{match[1]}_3RD_PARTY")
    addons = Path(env_addons).expanduser() if env_addons else documents / version / "3rdparty"
    root = (explicit or addons / "plugins" / _PACKAGE).expanduser().resolve()
    if not all((root / name).is_file() for name in ("__init__.py", "cli.py", "process.py", "transformations.csv")):
        raise ValueError(f"Fabrication Toolkit CLI is missing. Install it for the matching KiCad or supply --plugin-dir: {root}")
    return root


def _mask_profile(process_path, board_path, settings, pcb):
    """Record the installed plotter's explicit settings before running it."""
    try:
        module = ast.parse(process_path.read_text(encoding="utf-8-sig"))
    except SyntaxError as exc:
        raise ValueError(f"Invalid Gerber plotter in the installed Toolkit: {process_path}") from exc
    methods = [statement for cls in module.body if isinstance(cls, ast.ClassDef) and cls.name == "ProcessManager"
               for statement in cls.body if isinstance(statement, ast.FunctionDef) and statement.name == "generate_gerber"]
    if len(methods) != 1:
        raise ValueError("The installed Toolkit does not expose a recognized Gerber plotting method")
    values = {}
    inactive = []
    for statement in ast.walk(methods[0]):
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if not isinstance(target, ast.Attribute) or not target.attr.startswith("m_SolderMask"):
                continue
            native = getattr(settings, target.attr, None)
            if native is None:
                inactive.append(target.attr)
                continue
            if (not isinstance(statement.value, ast.Constant)
                    or type(statement.value.value) is not int or target.attr in values):
                raise ValueError(f"Could not audit the Toolkit's solder mask plot setting {target.attr}")
            plot = statement.value.value
            values[target.attr] = {"board_mm": pcb.ToMM(native), "plugin_mm": pcb.ToMM(plot), "matches": native == plot}
    for name in sorted(_MASK_KEYS):
        if name not in values:
            native = getattr(settings, name, None)
            if native is not None:
                values[name] = {"board_mm": pcb.ToMM(native), "plugin_mm": pcb.ToMM(native), "matches": True}
    project = json.loads(board_path.with_suffix(".kicad_pro").read_bytes())
    rules = project.get("board", {}).get("design_settings", {}).get("rules", {})
    board_text = board_path.read_text(encoding="utf-8")
    conflicts = []
    for name, value in values.items():
        key = _MASK_KEYS.get(name)
        from_project = key in rules
        from_board = bool(key and re.search(rf"^\s*\({key}\s+", board_text, flags=re.MULTILINE))
        explicit = from_project or from_board
        value["board_source"] = "project rules" if from_project else "board setup" if from_board else "KiCad default"
        if not value["matches"] and explicit:
            conflicts.append(name)
    return {"settings": values, "source": "Installed Toolkit ProcessManager.generate_gerber",
            "inactive_plugin_assignments": sorted(set(inactive)), "explicit_conflicts": sorted(conflicts),
            "matches_verified_board": all(item["matches"] for item in values.values())}


def _invoke_toolkit(plugin, board_path, temp, out, timeout):
    base = [sys.executable, "-B", "-m", f"{plugin.name}.cli"]
    env = {**os.environ, "TMPDIR": str(temp), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    help_log, run_log = out / "toolkit-help.log", out / "toolkit.log"
    deadline = time.monotonic() + timeout
    try:
        with help_log.open("wb") as stream:
            options = subprocess.run([*base, "--help"], cwd=plugin.parent, env=env,
                                     stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, check=False)
        help_text = help_log.read_text(encoding="utf-8", errors="replace")
        if options.returncode or "--excludeDNP" not in help_text:
            raise RuntimeError(f"Fabrication Toolkit CLI does not advertise the required options. See {help_log}")
        flags = ["--excludeDNP"]
        flags.extend(flag for flag in ("--nonInteractive", "--noBackup") if flag in help_text)
        command = [*base, "--path", str(board_path), *flags]
        with run_log.open("wb") as stream:
            result = subprocess.run(command, cwd=plugin.parent, env=env, stdout=stream,
                                    stderr=subprocess.STDOUT, timeout=max(0, deadline - time.monotonic()), check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Fabrication Toolkit CLI timed out. See {help_log} and {run_log}") from exc
    if result.returncode:
        raise RuntimeError(f"Fabrication Toolkit CLI exited {result.returncode}. See {run_log}")
    if "Fabrication Toolkit - Error" in run_log.read_text(encoding="utf-8", errors="replace"):
        raise RuntimeError(f"Fabrication Toolkit reported an export failure. See {run_log}")
    return {"command": command, "help_log": str(help_log), "log": str(run_log), "exit_code": result.returncode}


def _check_archive(path, copper_layers, drilled):
    try:
        with ZipFile(path) as archive:
            members = archive.infolist()
            names = [entry.filename for entry in members]
            if (not members or len(names) != len(set(names)) or any(
                not entry.file_size or PurePosixPath(entry.filename).name != entry.filename or "\\" in entry.filename
                for entry in members
            ) or archive.testzip() is not None):
                raise ValueError("Tool-generated Gerber ZIP has empty, unsafe or damaged entries")
            plots = {PurePosixPath(name).suffix[1:].casefold() for name in names}
            if (_ARCHIVE_LAYERS - plots or
                    sum(ext in {"gtl", "gbl"} or bool(re.fullmatch(r"g\d+", ext)) for ext in plots) != copper_layers):
                raise ValueError("Tool-generated Gerber ZIP lacks an outline, masks or an enabled copper layer")
            drills = [name for name in names if name.casefold().endswith(".drl")]
            if drilled and not drills:
                raise ValueError("Tool-generated Gerber ZIP lacks drill data for drilled pads or vias")
            for name in drills:
                with archive.open(name) as stream:
                    if not stream.read(1024).lstrip().startswith(b"M48"):
                        raise ValueError(f"Tool-generated drill file lacks its Excellon header: {name}")
    except BadZipFile as exc:
        raise ValueError(f"Invalid tool-generated Gerber ZIP: {path}") from exc
    return {"entries": names, "copper_layers": copper_layers, "drill_files": drills}


def _has_drills(board, pcb):
    return (any(isinstance(item, pcb.PCB_VIA) for item in board.GetTracks())
            or any(pad.GetDrillSize().x or pad.GetDrillSize().y
                   for fp in board.GetFootprints() for pad in fp.Pads()))


def _archive_path(production):
    archives = sorted(production.glob("*.zip"))
    if len(archives) != 1 or not archives[0].is_file():
        raise RuntimeError("The Toolkit did not produce exactly one production Gerber ZIP. See toolkit.log")
    return archives[0]


def _artifact_inventory(staged, destination):
    return {file.name: {"path": str(destination / file.name), "bytes": file.stat().st_size,
                        "sha256": sha256(file)} for file in sorted(staged.iterdir())}


def fabricate(board_path, brief, parts, out, *, kicad_cli, plugin_dir=None, timeout=60, drc_timeout=30,
              assembly_scope=None, min_spacing_mm=None, fab_profile=None):
    """Stage, verify, plot and reconcile the handoff without altering the input."""
    import pcbnew as pcb

    from .assembly import prepare_assembly, verify_assembly
    from .placement import inspect

    process = selected_profile(board_path, fab_profile)
    original = project_hashes(board_path)
    report_path = out / "fabrication.json"
    staged = copy_project(board_path, out / "project")
    check_project(staged, original, include_board=True)
    try:
        electrical = verify(staged, kicad_cli=kicad_cli, output_dir=out / "check", timeout=drc_timeout,
                            critical_checks=brief.get("critical") if brief is not None else None,
                            routing_quality=brief.get("routing_quality") if brief is not None else None,
                            fab_profile=fab_profile)
        board = pcb.LoadBoard(str(staged))
        if board is None or not list(board.GetFootprints()):
            raise ValueError(f"Fabrication requires a populated native PCB: {board_path}")
        mechanical = inspect(board, brief) if brief is not None else None
        summary = {"status": "incomplete", "board": str(staged), "fabrication": str(report_path),
                   "verification": electrical, "fabrication_ready": False, "assembly_ready": False,
                   "physical_brief_supplied": brief is not None}
        if mechanical is not None:
            write_json(out / "mechanical.json", mechanical)
            summary["mechanical"] = str(out / "mechanical.json")
        if process is not None:
            summary["fab_profile"] = process.as_dict()
            if electrical.get("fab_profile", {}).get("profile") != process.slug:
                raise RuntimeError("Selected fabrication profile has no matching native verification receipt")
        if electrical["status"] != "complete" or (mechanical is not None and not (
            mechanical["passes_geometry"] and mechanical["passes_required_coverage"]
        )) or not profile_passes(electrical):
            summary["detail"] = ("Resolve the native fabrication profile findings before plotting"
                                 if not profile_passes(electrical) else
                                 "Resolve the checked electrical or mechanical findings before fabrication")
            write_json(report_path, summary)
            return summary

        plugin = _plugin_path(pcb, plugin_dir)
        plugin_files = sorted(file for file in plugin.iterdir() if file.is_file() and file.suffix in {".py", ".csv"})
        plugin_hashes = {file.name: sha256(file) for file in plugin_files}
        profile = _mask_profile(plugin / "process.py", staged, board.GetDesignSettings(), pcb)
        summary["plot_profile"] = profile
        if profile["explicit_conflicts"]:
            summary["detail"] = "The installed Toolkit would override explicit solder mask requirements"
            write_json(report_path, {**summary, "toolkit": {"path": str(plugin), "hashes": plugin_hashes}})
            return summary

        netlist = export_netlist(staged.with_suffix(".kicad_sch"), kicad_cli, out / "schematic", drc_timeout)
        components, _ = read_netlist(netlist)
        with TemporaryDirectory(prefix="fabrication-", dir=out) as directory:
            work = Path(directory)
            scratch = work / "upstream-tmp"
            scratch.mkdir()
            export_board = copy_project(staged, work / "project")
            export_copy = pcb.LoadBoard(str(export_board))
            if export_copy is None:
                raise RuntimeError("KiCad could not load the disposable assembly export board")
            before_overlay = sha256(export_board)
            prepared = prepare_assembly(export_copy, components, parts, pcb, scope=assembly_scope)
            if not pcb.SaveBoard(str(export_board), export_copy, True):
                raise RuntimeError("KiCad could not save the disposable assembly export board")
            export_hashes = project_hashes(export_board)
            check_project(export_board, {path: digest for path, digest in original.items() if path != staged.name})
            tool = _invoke_toolkit(plugin, export_board, scratch, out, timeout)
            production = export_board.parent / "production"
            archive = _archive_path(production)
            archive_report = _check_archive(archive, board.GetCopperLayerCount(), _has_drills(board, pcb))
            check_project(export_board, export_hashes, include_board=True)
            if any(sha256(file) != plugin_hashes[file.name] for file in plugin_files):
                raise RuntimeError("An installed Toolkit file changed during export")
            publish, ready = out / "production", work / "ready"
            ready.mkdir()
            release_archive = ready / "gerbers.zip"
            shutil.copyfile(archive, release_archive)
            spacing = check_copper_archive(release_archive, **copper_options(
                process, min_spacing_mm, board.GetCopperLayerCount()))
            if process is not None:
                spacing["fab_profile"] = process.as_dict()
            spacing_path = out / "copper-spacing.json"
            write_json(spacing_path, spacing)
            summary["copper_spacing"] = {"status": spacing["status"], "report": str(spacing_path),
                                         "archive_sha256": spacing["archive_sha256"]}
            if process is not None:
                same_net = spacing.get("same_net_track_spacing", {"status": "unverified"})
                summary["copper_spacing"]["same_net_track_spacing"] = {
                    key: same_net[key] for key in ("status", "minimum_spacing_mm") if key in same_net
                }
            evidence = {
                "source_project_hashes": original, "before_overlay_sha256": before_overlay,
                "export_board_sha256": export_hashes[export_board.name],
                "schematic_netlist": {"path": str(netlist), "sha256": sha256(netlist)},
                "archive": {"plugin_filename": archive.name, **archive_report},
                "toolkit": {"path": str(plugin), "hashes": plugin_hashes, **tool},
            }
            if spacing["status"] != "pass" or (process is not None and same_net["status"] != "pass"):
                summary["detail"] = "Copper spacing did not pass. See copper-spacing.json for layer findings."
                write_json(report_path, {**summary, **evidence})
                return summary
            scoped_bom = work / "assembly-bom.csv" if assembly_scope is not None else None
            assembly = verify_assembly(prepared, production / "bom.csv", production / "positions.csv",
                                       scoped_bom_path=scoped_bom)
            assembly_ok = assembly["status"] == "complete"
            diagnostics = out / "assembly-diagnostics"
            assembly_stage = ready if assembly_ok else work / "diagnostics"
            if not assembly_ok:
                assembly_stage.mkdir()
            if (production / "netlist.ipc").is_file():
                shutil.copyfile(production / "netlist.ipc", ready / "netlist.ipc")
            for name in _ASSEMBLY_OUTPUTS:
                path = production / name
                if assembly_scope is not None and assembly_ok:
                    if name == "designators.csv":
                        continue  # The Toolkit's auxiliary inventory lists the entire board.
                    if name == "bom.csv":
                        path = scoped_bom
                if path.is_file():
                    shutil.copyfile(path, assembly_stage / name)
            artifacts = _artifact_inventory(ready, publish)
            if artifacts["gerbers.zip"]["sha256"] != spacing["archive_sha256"]:
                raise RuntimeError("Production Gerber ZIP changed after the copper spacing check")
            summary.update(status="complete" if assembly_ok else "incomplete", fabrication_ready=True,
                           assembly_ready=assembly_ok, artifacts=artifacts, assembly=str(out / "assembly.json"))
            if not assembly_ok:
                summary["detail"] = "Fabrication files were exported. Resolve the assembly part or file findings before ordering assembly."
                summary["assembly_findings"] = [{key: value for key, value in item.items()
                                                 if key in {"kind", "reference", "table", "detail"}}
                                                for item in assembly["findings"][:5]]
                summary["diagnostic_artifacts"] = _artifact_inventory(assembly_stage, diagnostics)
            write_json(out / "assembly.json", {"prepared": prepared, "reconciliation": assembly})
            write_json(report_path, {
                **summary, **evidence,
                "procurement": "Local part assignments and file reconciliation only. Catalog availability and assembly acceptance are unverified.",
            })
            if not assembly_ok:
                assembly_stage.rename(diagnostics)
            ready.rename(publish)
            return summary
    finally:
        check_project(staged, original, include_board=True)
        check_project(board_path, original, include_board=True)
