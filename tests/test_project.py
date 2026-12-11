"""Staging preserves existing 3D assets referred to by a board or local library."""

from pathlib import Path
import tempfile
import unittest

from tweakie.project import copy_project, project_hashes


class ProjectModelAssets(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.project = self.work / "source"
        self.project.mkdir()
        self.board = self.project / "design.kicad_pcb"
        self.board.with_suffix(".kicad_sch").write_text("(kicad_sch)")
        self.board.with_suffix(".kicad_pro").write_text("{}")

    def test_existing_references_are_staged(self):
        self.board.write_text(
            '(kicad_pcb (footprint "Parts:Test" '
            '(model "${KIPRJMOD}/3d-models/nested/body model.step") '
            '(model ${KIPRJMOD}/3d-models/pins.wrl) '
            '(model "${KIPRJMOD}/missing.step") (model "${KICAD10_3DMODEL_DIR}/stock.step")))'
        )
        (self.project / "fp-lib-table").write_text(
            '(fp_lib_table (lib (name "Parts") (uri "${KIPRJMOD}/Parts.pretty") (type "KiCad")))'
        )
        library = self.project / "Parts.pretty"
        library.mkdir()
        (library / "Test.kicad_mod").write_text(
            '(footprint "Test" (model "$(KIPRJMOD)/library-models/detail.wrl"))'
        )
        models = ("3d-models/nested/body model.step", "3d-models/pins.wrl", "library-models/detail.wrl")
        for relative in models:
            path = self.project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode())
        (self.project / "3d-models/unreferenced.step").write_bytes(b"unused")
        expected = project_hashes(self.board)
        copied = copy_project(self.board, self.work / "staged")
        self.assertEqual(project_hashes(copied), expected)
        for relative in models:
            self.assertEqual((copied.parent / relative).read_bytes(), relative.encode())
        self.assertFalse((copied.parent / "missing.step").exists())
        self.assertFalse((copied.parent / "3d-models/unreferenced.step").exists())

    def test_model_link_cannot_escape_the_project(self):
        (self.work / "outside.step").write_bytes(b"external")
        (self.project / "linked.step").symlink_to(self.work / "outside.step")
        self.board.write_text('(kicad_pcb (footprint "Test" (model "${KIPRJMOD}/linked.step")))')
        with self.assertRaisesRegex(ValueError, "must be inside"):
            copy_project(self.board, self.work / "staged")
        self.assertFalse((self.work / "staged").exists())
