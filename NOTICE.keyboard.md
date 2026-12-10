# Optional keyboard dependencies

The keyboard command invokes upstream kbplacer as a separate process. The wheel contains the adapter. The keyboard command can fetch the pinned upstream archives from PyPI on first use and records their SHA-256 hashes in its run report. The optional `keyboard` installation extra lists the same dependencies.

| Upstream package | Version | License |
|---|---|---|
| [kbplacer](https://github.com/adamws/kicad-kbplacer/tree/v0.19) | 0.19 | GPL-3.0 |
| [kicad-skip](https://pypi.org/project/kicad-skip/0.2.5/) | 0.2.5 | LGPL-2.0-or-later |
| [sexpdata](https://pypi.org/project/sexpdata/1.0.2/) | 1.0.2 | BSD-2-Clause |

The cached archives remain the upstream downloads. This distribution does not incorporate their source files.
