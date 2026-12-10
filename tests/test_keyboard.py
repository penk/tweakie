"""Check the optional keyboard toolchain and its generated projects."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tweakie import _keyboard_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = [[{"a": 0}, "0,0", "0,1"], ["1,0", "1,1"]]


class KeyboardRuntimeTests(unittest.TestCase):
    def test_cold_fetch_promotes_only_checked_bytes(self):
        body = b"pinned package contents"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "runtime.whl"
            with patch.object(runtime, "urlopen", return_value=io.BytesIO(body)):
                runtime._download("https://files.pythonhosted.org/package", path,
                                  hashlib.sha256(body).hexdigest())
            self.assertEqual(path.read_bytes(), body)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_bad_cache_digest_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "cache"
            cache.mkdir()
            failed = cache / runtime._ARTIFACTS[0][2]
            failed.write_bytes(b"corrupt cached archive")
            payload = io.BytesIO(b"corrupt response")
            with patch.dict(os.environ, {"TWEAKIE_KEYBOARD_CACHE": str(cache)}):
                with patch.object(runtime, "_installed", return_value=False):
                    with patch.object(runtime, "urlopen", return_value=payload):
                        with self.assertRaisesRegex(RuntimeError, "checksum does not match"):
                            runtime.prepare(root / "runtime")
            self.assertEqual(list(cache.iterdir()), [failed])
            self.assertEqual(failed.read_bytes(), b"corrupt cached archive")
            self.assertFalse((root / "runtime").exists())

    def test_archive_cannot_write_outside_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(RuntimeError, "Unexpected member"):
                runtime._copy_member("../escaped.py", io.BytesIO(b""), root / "runtime")
            self.assertFalse((root / "escaped.py").exists())


class KeyboardWorkflowTests(unittest.TestCase):
    def test_stock_generation_reopened_in_kicad10(self):
        try:
            import pcbnew
        except ImportError:
            self.skipTest("KiCad Python bindings unavailable")
        if not pcbnew.Version().startswith("10."):
            self.skipTest("The optional RGB workflow requires a KiCad 10 venv")
        if not os.environ.get("TWEAKIE_TEST_KEYBOARD"):
            self.skipTest("Set TWEAKIE_TEST_KEYBOARD to allow the optional upstream runtime fetch")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "fixture.json"
            original = json.dumps(LAYOUT)
            source.write_text(original, encoding="utf-8")
            output = root / "run"
            result = subprocess.run(
                [str(ROOT / "tweakie"), "keyboard", "rgb", str(source), "--out", str(output)],
                cwd=root, env={**os.environ, "KICAD_PYTHON": sys.executable}, text=True,
                capture_output=True, timeout=160, check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["generation_status"], "complete")
            self.assertEqual(report["status"], "incomplete")
            counts = report["inventory"]
            self.assertEqual(
                tuple(counts[k] for k in ("leds", "capacitors", "chain_links", "numbered_endpoints")),
                (4, 4, 3, 40),
            )
            self.assertEqual((counts["footprints"], counts["linked_footprints"]), (16, 16))
            self.assertEqual(counts["matched_nonempty_symbol_fields"], 20)
            self.assertEqual((counts["tracks"], counts["vias"]), (0, 0))
            self.assertEqual(report["backend"]["version"], "0.19")
            self.assertEqual(source.read_text(encoding="utf-8"), original)
            self.assertTrue(Path(report["board"]).is_file())


if __name__ == "__main__":
    unittest.main()
