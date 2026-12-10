# Tweakie

Build your next mechanical keyboard before you’ve found room for the last one.

Tweakie places and routes two-layer KiCad boards for agents. Give it a schematic and a placement brief, or an existing board and an edited schematic. It works on a copy and writes JSON reports that show what still needs fixing.

If you’re an agent opening this repository, clone it, run the [board check](#check-a-board), and report the verification counts.

<img src="assets/keyboard-fortune.jpg" width="400" alt="Four-panel comic where a fortune teller predicts a small apartment filled with mechanical keyboards.">

<sub>Keyboard edit of <a href="https://jakelikesonions.com/post/158707858999/the-future-more-of-the-present">a Jake Likes Onions comic</a>.</sub>

## Check a board

```sh
git clone https://github.com/penk/tweakie.git tweakie
cd tweakie
```

On macOS, point `KICAD_APP` at your KiCad app bundle. Use its Python and CLI together.

```sh
KICAD_APP=/Applications/KiCad/KiCad.app
"$KICAD_APP/Contents/Frameworks/Python.framework/Versions/Current/bin/python3" \
  -m venv --system-site-packages .venv-kicad
export KICAD_CLI="$KICAD_APP/Contents/MacOS/kicad-cli"
```

On a system where `python3` can import KiCad’s `pcbnew`, run `python3 -m venv --system-site-packages .venv-kicad` and use the matching `kicad-cli` on your `PATH`.

```sh
./tweakie verify tests/fixtures/repair/original/monitor.kicad_pcb --out runs/first-check
```

Look for `status: complete` in `runs/first-check/run.json`, with zero rule violations, open connections and schematic parity findings. KiCad’s full DRC report is in `runs/first-check/check/drc.json`. Use a fresh output directory when you run it again.

The fixture passes with KiCad 8.0.9 and 10.0.5 on macOS. Autorouting also needs a Java 21 JDK and Freerouting 2.1.0.

Run `./tweakie schema` for the placement brief and read the [Tweakie agent skill](skills/tweakie/SKILL.md) before working on your own board.
