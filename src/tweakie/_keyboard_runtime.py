"""Load a pinned keyboard toolchain only when the optional command runs."""

import importlib.metadata
import os
import shutil
import ssl
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
import zipfile

from .project import sha256

VERSION = "0.19"
_ARTIFACTS = (
    ("kbplacer", VERSION, "kbplacer-0.19.tar.gz",
     "cd/09/d2ea3a7fea51091cc40dfe4d7c8deb847e3e1d65049a94dff85896d17fe1",
     "6044b66a3a56d8792c61db83724aadfb36969cf0c08f84287f3317bcdafe387d"),
    ("kicad-skip", "0.2.5", "kicad_skip-0.2.5-py3-none-any.whl",
     "83/be/d6d94eb42f93f59d2ccdf07feffe7b34eb6c00ad5cf3a85f2af1f9c8c5e6",
     "276ba578d42859d3e3db5d39881853b8d3dcf28ec11f37ae363f8b23a0a83888"),
    ("sexpdata", "1.0.2", "sexpdata-1.0.2-py3-none-any.whl",
     "f1/f3/ec9f8cc20dc1f34c926f0ec3f43b73fa2da59cf08e432fb8ae5b666b2027",
     "b39c918f055a85c5c35c1d4f7930aabb176bd29016e5ba5692e7e849914b2a1a"),
)


def _installed():
    if sys.version_info < (3, 10):
        return False
    try:
        return all(importlib.metadata.version(name) == version
                   for name, version, *_ in _ARTIFACTS)
    except importlib.metadata.PackageNotFoundError:
        return False


def _download(url, path, digest):
    temporary = None
    try:
        context = ssl.create_default_context()
        macos_certificates = Path("/etc/ssl/cert.pem")
        if (sys.platform == "darwin" and not context.get_ca_certs()
                and macos_certificates.is_file()):
            # The bundled macOS interpreter can point OpenSSL at an absent
            # system Python framework. macOS ships a separate PEM trust store.
            context.load_verify_locations(cafile=str(macos_certificates))
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            with urlopen(url, timeout=15, context=context) as response:
                data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise RuntimeError(f"Unexpected size for keyboard dependency at {url}")
            stream.write(data)
        if sha256(temporary) != digest:
            raise RuntimeError(f"Keyboard dependency checksum does not match: {path.name}")
        temporary.replace(path)
    except OSError as error:
        raise RuntimeError(f"Could not download {path.name} from PyPI: {error}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _copy_member(filename, stream, destination):
    relative = PurePosixPath(filename)
    if relative.is_absolute() or ".." in relative.parts or "\\" in filename or ":" in filename:
        raise RuntimeError(f"Unexpected member in keyboard dependency: {filename}")
    target = destination.joinpath(*relative.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    with stream, target.open("wb") as saved:
        shutil.copyfileobj(stream, saved)


def _extract(archive, destination):
    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as files:
            for item in files.infolist():
                if not item.is_dir():
                    _copy_member(item.filename, files.open(item), destination)
        return
    with tarfile.open(archive, "r:gz") as files:
        for item in files:
            parts = PurePosixPath(item.name).parts
            if (item.isfile() and parts[:2] == (f"kbplacer-{VERSION}", "kbplacer")
                    and len(parts) == 3 and parts[-1].endswith(".py")):
                _copy_member("/".join(parts[1:]), files.extractfile(item), destination)


def prepare(destination):
    """Return a subprocess environment and pinned dependency provenance."""
    env = {**os.environ, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    if _installed():
        return env, {
            "mode": "installed_extra",
            "packages": {name: version for name, version, *_ in _ARTIFACTS},
        }
    cache = Path(os.environ.get(
        "TWEAKIE_KEYBOARD_CACHE", Path.home() / ".cache" / "tweakie" / "keyboard"
    )).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    artifacts = {}
    for name, version, filename, location, digest in _ARTIFACTS:
        path = cache / filename
        url = f"https://files.pythonhosted.org/packages/{location}/{filename}"
        reused = path.is_file() and sha256(path) == digest
        if not reused:
            _download(url, path, digest)
        if sha256(path) != digest:
            raise RuntimeError(f"Keyboard dependency changed during preparation: {path}")
        _extract(path, destination)
        artifacts[name] = {"version": version, "url": url, "sha256": digest,
                           "source": "cache" if reused else "download"}
    env["PYTHONPATH"] = str(destination)
    return env, {"mode": "managed", "cache": str(cache), "artifacts": artifacts,
                 "within_kbplacer_python_support": sys.version_info >= (3, 10)}
