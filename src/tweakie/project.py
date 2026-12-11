"""Stage KiCad project files and retain evidence of the input rules."""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path


_SHEET_PATH = re.compile(r'\(property\s+"Sheet\s*file"\s+"((?:[^"\\]|\\.)*)"', re.I)
_MODEL_PATH = re.compile(r'\(model\s+("(?:[^"\\]|\\.)*"|[^\s()"]+)')
_SEXPR_TOKEN = re.compile(r'\s+|[#;][^\r\n]*|[()]|"(?:[^"\\]|\\.)*"|[^\s()"]+')
_PROJECT_PREFIXES = ("${KIPRJMOD}/", "$(KIPRJMOD)/")
FAB_PROFILE_SUFFIX = ".tweakie-fab.json"


def _unescape(value):
    return re.sub(r'\\(["\\])', r'\1', value)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _project_relative(root, path):
    try:
        path.resolve().relative_to(root)
        return Path(os.path.abspath(path)).relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Local project dependency must be inside {root}: {path}") from exc


def read_library_table(path):
    """Read KiCad library rows while retaining aliases and disabled entries."""
    data = path.read_text(encoding="utf-8-sig")
    root = []
    stack = [root]
    end = 0
    for token in _SEXPR_TOKEN.finditer(data):
        if token.start() != end:
            raise ValueError(f"Malformed KiCad library table: {path}")
        end = token.end()
        value = token.group()
        if value == "(":
            child = []
            stack[-1].append(child)
            stack.append(child)
        elif value == ")":
            if len(stack) == 1:
                raise ValueError(f"Malformed KiCad library table: {path}")
            stack.pop()
        elif not (value.isspace() or value.startswith(("#", ";"))):
            stack[-1].append(_unescape(value[1:-1]) if value.startswith('"') else value)
    if (end != len(data) or len(stack) != 1 or len(root) != 1
            or not isinstance(root[0], list) or not root[0]
            or root[0][0] not in ("fp_lib_table", "sym_lib_table")):
        raise ValueError(f"Malformed KiCad library table: {path}")
    rows = {}
    for row in root[0][1:]:
        if not isinstance(row, list) or not row:
            raise ValueError(f"Malformed KiCad library row: {path}")
        if row[0] != "lib":
            continue
        fields = {}
        for field in row[1:]:
            if (not isinstance(field, list) or len(field) not in (1, 2)
                    or not all(isinstance(item, str) for item in field) or field[0] in fields):
                raise ValueError(f"Malformed KiCad library row: {path}")
            fields[field[0]] = field[1] if len(field) == 2 else True
        alias = fields.get("name")
        if not isinstance(alias, str) or not alias or alias in rows:
            raise ValueError(f"Missing or duplicate KiCad library alias in {path}")
        rows[alias] = fields
    return rows


def _project_models(root, files):
    models = set()
    for member in sorted(files):
        if member.suffix not in (".kicad_pcb", ".kicad_mod"):
            continue
        for value in _MODEL_PATH.findall((root / member).read_text(encoding="utf-8")):
            uri = _unescape(value[1:-1]) if value.startswith('"') else value
            if uri.startswith(_PROJECT_PREFIXES):
                model = root / uri.split("/", 1)[1]
                # Models support visualization. A missing optional model must
                # not block staging a board for layout or verification.
                if model.is_file():
                    models.add(_project_relative(root, model))
    return models


def _project_layout(source, *, include_models=False):
    source = source.resolve(strict=True)
    if not source.is_file() or source.suffix not in (".kicad_pcb", ".kicad_sch"):
        raise ValueError(f"Expected a KiCad PCB or schematic file: {source}")
    root = source.parent
    schematic = source.with_suffix(".kicad_sch")
    initially_required = {source, source.with_suffix(".kicad_pro"), schematic}
    for path in initially_required:
        if not path.is_file():
            raise ValueError(f"Missing project member: {path}")
    files = {path.relative_to(root) for path in initially_required}
    directories = set()

    pending = [schematic]
    seen = set()
    while pending:
        sheet = pending.pop()
        rel = _project_relative(root, sheet)
        if rel in seen:
            continue
        seen.add(rel)
        for value in _SHEET_PATH.findall(sheet.read_text(encoding="utf-8")):
            name = Path(_unescape(value))
            if name.is_absolute():
                raise ValueError(f"Use a project-relative sheet path in {sheet}: {name}")
            child = sheet.parent / name
            if not child.is_file():
                raise ValueError(f"Missing schematic sheet: {child}")
            pending.append(child)
    files.update(seen)

    rules = source.with_suffix(".kicad_dru")
    if rules.is_file():
        files.add(rules.relative_to(root))
    binding = source.with_suffix(FAB_PROFILE_SUFFIX)
    if binding.is_symlink() or (binding.exists() and not binding.is_file()):
        raise ValueError(f"Fabrication profile binding must be a regular project file: {binding}")
    if binding.is_file():
        files.add(binding.relative_to(root))
    for basename in ("fp-lib-table", "sym-lib-table"):
        table = root / basename
        if not table.is_file():
            continue
        files.add(Path(basename))
        for row in read_library_table(table).values():
            if "disabled" in row:
                continue
            uri = row.get("uri")
            if not isinstance(uri, str) or not uri:
                raise ValueError(f"Missing KiCad library URI in {table}")
            if uri.startswith(_PROJECT_PREFIXES):
                uri = uri.split("/", 1)[1]
            if Path(uri).is_absolute() or uri.startswith(("$", "~")) or "://" in uri:
                continue
            library = root / uri
            if library.is_file():
                files.add(_project_relative(root, library))
            elif library.is_dir():
                directories.add(_project_relative(root, library))
                files.update(_project_relative(root, child) for child in library.rglob("*")
                             if child.is_file())
            else:
                raise ValueError(f"Missing project-local KiCad library: {library}")
    if include_models:
        files.update(_project_models(root, files))
    return sorted(files), sorted(directories)


def project_files(source):
    files, _ = _project_layout(source)
    return files


def project_hashes(source, *, include_board=True):
    root = source.resolve().parent
    return {path.as_posix(): sha256(root / path) for path in project_files(source)
            if include_board or path != Path(source.with_suffix(".kicad_pcb").name)}


def copy_project(source, out, *, exist_ok=False):
    source = source.resolve(strict=True)
    out = out.resolve()
    if out == source.parent:
        raise ValueError(f"Project output must differ from the input directory: {out}")
    # Board edits can replace model references. Keep optional model discovery
    # out of the protected project file set used for electrical verification.
    files, directories = _project_layout(source, include_models=True)
    out.mkdir(parents=True, exist_ok=exist_ok)
    if any((out / relative).exists() for relative in files):
        raise ValueError(f"Project output overlaps existing project files: {out}")
    for relative in directories:
        (out / relative).mkdir(parents=True, exist_ok=True)
    for relative in files:
        target = out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source.parent / relative, target)
    return out / source.name


def check_project(board, expected, *, include_board=False):
    actual = project_hashes(board, include_board=include_board)
    differences = sorted(name for name in actual.keys() | expected.keys()
                         if actual.get(name) != expected.get(name))
    if differences:
        raise RuntimeError(f"Project members changed: {', '.join(differences)}")
