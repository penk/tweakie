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

## Check routing quality

Put via and tap limits in the placement brief when a closed net alone isn't enough.

```json
{
  "routing_quality": {
    "max_vias": 2,
    "branches": [{
      "name": "Sensor tap",
      "net": "/SENSE",
      "tap": ["J3", "1"],
      "trunk_start": ["J1", "1"],
      "trunk_end": ["J2", "1"],
      "max_branch_length_mm": 25
    }]
  }
}
```

`max_vias` counts physical vias on the whole board. Each branch stops where the tap first joins the chosen trunk. Length follows the planar trace centerline, and the report counts via transitions separately. Branch checks require an unambiguous two-layer track and via path, with centered plated-pad transitions where used. A loop or unsupported copper such as a zone on the declared net leaves the branch unmeasured and fails the check.

Save the example as `monitor-quality.json` and run it against the bundled monitor board. Expect a 22.139 mm tap and zero vias.

```sh
./tweakie verify tests/fixtures/repair/original/monitor.kicad_pcb \
  --brief monitor-quality.json --out runs/monitor-quality
```

Read `check/routing-quality.json` in the run directory. A quality failure gives exit 2 even if KiCad reports no violations, opens or parity findings. The same brief gates `route`, `solve` and `fabricate`. `route-frames` may complete its requested links with other nets still open, but a declared quality failure keeps that operation incomplete. Local routing steps can return a checked partial board and retain limits that already passed.

## Route in local axes

Use `route-frames` for links that should follow a rotated group of footprints. Each link names two same-net pads, a copper layer and one or two frames. A frame takes its angle from a footprint reference or an explicit KiCad angle. The search uses the frame's axes and 45° diagonals, without vias.

```json
{
  "links": [{
    "start": {"reference": "J1", "pad": "1"},
    "end": {"reference": "J2", "pad": "1"},
    "layer": "F.Cu",
    "frames": [{"angle_deg": 30}]
  }]
}
```

Try the monitor example after setting up KiCad above. `ripup` removes the straight `/SENSE` trace between pins J1.1 and J2.1 on a copy. Its exit code 2 is expected because the copy has one open connection. The plan reconnects those pins on `F.Cu` in a 30° frame.

```sh
examples=tests/fixtures
./tweakie ripup "$examples/repair/original/monitor.kicad_pcb" \
  --uuid 4315b23a-a32a-4a7e-b760-0ecbb092df69 \
  --out runs/monitor-open || test "$?" -eq 2
./tweakie route-frames runs/monitor-open/project/monitor.kicad_pcb \
  --connections "$examples/route-frames/monitor-sense.json" \
  --out runs/monitor-frames
```

When using the installed wheel, activate the KiCad Python environment, set `examples="$VIRTUAL_ENV/share/tweakie/examples"`, and run `tweakie` in place of `./tweakie`. The monitor project and plan are both included. Run `tweakie schema --kind route-frames` to write your own plan. Use pad kind `paste` or `plated_through_hole` when a pad number identifies more than one copper land on the requested layer.

Read `route-frames.json` for each link's result and the exact copper UUIDs. Exit 0 means the saved output connects the requested pads. Check `remaining_opens` before using that output as a finished board. Exit 2 means the run couldn't complete the plan. It can still return a checked partial board, so use the reported `board` path. Pass `--brief` to recheck the original mechanical and critical constraints, and use `route` for the remaining joins. Use KiCad 10 when a requested net has an assigned copper zone.
