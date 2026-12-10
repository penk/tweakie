# Tweakie: Put your agent on KiCad duty

<p align="center">
  <img src="assets/keyboard-fortune.jpg" width="640" alt="A fortune teller predicts that a man will live alone in a small apartment with a lot of mechanical keyboards.">
</p>

> Now you can produce more mechanical keyboards faster!

<sub>Original comic by <a href="https://jakelikesonions.com/post/158707858999/the-future-more-of-the-present">Jake Likes Onions</a>. Keyboard version posted by <a href="https://www.reddit.com/r/MechanicalKeyboards/comments/8r801t/fortune_teller/">u/Batfrog on r/MechanicalKeyboards</a>.</sub>

Tweakie places and routes two-layer KiCad boards for agents. Give it a schematic and a placement brief, or an existing board and an edited schematic. It works on a copy and writes JSON reports that show what still needs fixing.

If you’re an agent opening this repository, clone it, run the [board check](#check-a-board), and report the verification counts.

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
