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

### Fabrication copper spacing

Install the fabrication geometry dependencies in the same virtual environment.

```sh
.venv-kicad/bin/python -m pip install '.[fabrication]'
./tweakie fabricate board.kicad_pcb --min-spacing-mil 3.5 --out runs/fabrication
./tweakie check-copper order.zip --min-spacing-mm 0.10 --out copper-spacing.json
```

The default spacing floor is 3.5 mil (0.0889 mm). Set `--min-spacing-mm` or `--min-spacing-mil` to the spacing required by the actual order, including layer count and copper weight. The floor is applied to every copper layer. For standalone checks of legacy Protel filenames without a Gerber job or X2 stack information, supply `--copper-layers` with the actual stack's layer count.

`fabricate` checks the exact Gerber ZIP after native verification and before publishing `production`. The report records its SHA-256, layer coverage, geometry witnesses in Gerber coordinates and source attributes where available. It measures the visible gap after composing copper, independent of net names. Continuous joins and simple corner tapers do not create a spacing failure. A real open slot between connected copper can fail. The reported uncertainty band accounts for approximating curved edges. Incomplete layer coverage, unsupported Gerber constructs, a missing geometry backend or a measurement inside that band block publication. Standalone `check-copper` exits 0 for a pass and 2 for a failure or unverified check.

The checker supports flat ZIPs of positive RS-274X copper with KiCad-style regions and common flash and stroke apertures. It checks copper spacing and exposed slots only. Fabrication rules for minimum copper width, acid traps, solder mask, drill clearances and process-wide DFM still need their own checks.

### Fabrication profiles

Choose the board's purchase process from the offline catalog. Each profile lists its source, stack, limits and manual checks. See the [fabrication profile notice](NOTICE.fabrication.md) for the official capabilities table, covered rules and advisory treatment.

```sh
./tweakie fab-profiles
./tweakie fab-profiles jlcpcb-4l-1oz-0.5oz
./tweakie verify board.kicad_pcb --fab-profile jlcpcb-4l-1oz-0.5oz --out runs/early-check
./tweakie fab-stage board.kicad_pcb --fab-profile jlcpcb-4l-1oz-0.5oz --out runs/profile-stage
./tweakie route runs/profile-stage/project/board.kicad_pcb --out runs/profile-route
./tweakie fabricate board.kicad_pcb --fab-profile jlcpcb-4l-1oz-0.5oz --out runs/profile-order
./tweakie check-copper order.zip --fab-profile jlcpcb-4l-1oz-0.5oz --out order-copper.json
```

`verify` runs the saved KiCad rules and an independent native process check for track width, copper edge spacing and covered hole, slot and via constraints. The profile report keeps separate counts and exact native findings. Layer-count and authored copper-weight mismatches block the check. When a board omits its copper weights, the selected process supplies the intended order weights, recorded as an order declaration. Native verification marks plotted checks as deferred.

`fab-stage` saves an editable copy with additive native minimums. It keeps existing stricter minimums, custom rules and PCB geometry. A result can have `editable_project_ready: true` and ordinary open nets to route. Keep the `<board>.tweakie-fab.json` binding alongside the copied project. Tweakie preserves it and automatically applies the selected process during routing, verification and fabrication. A single `verify --fab-profile` run leaves the input unbound.

At release, the selected process adds per-layer copper spacing and a separate 0.25 mm rule for exposed gaps between same-net tracks. The same-net rule uses net attributes from the plotted copper. Missing attributes required for the measurement block release. An explicit `--min-spacing-mm` or `--min-spacing-mil` can tighten each layer floor. `fabricate` publishes only after its native checks and final Gerber audit pass. The catalog also records checks that need separate review, including solder mask, silkscreen and process exceptions.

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

## Measure the shape of a named path

Add a `shape` object to a named same-net pad-to-pad path. An empty object reports turns and straight legs with the defaults. Supply frames to also measure how much straight copper follows their axes or 45° diagonals.

```json
{
  "paths": [{
    "name": "Sensor signal",
    "net": "/SENSE",
    "start": ["J1", "1"],
    "end": ["J2", "1"],
    "shape": {
      "angle_tolerance_deg": 2,
      "short_counterturn_leg_mm": 1,
      "frames": [{ "angle_deg": 0 }, { "reference": "J2" }]
    }
  }]
}
```

Save this as `monitor-shape.json` to run `./tweakie critical tests/fixtures/repair/original/monitor.kicad_pcb --checks monitor-shape.json --out runs/monitor-shape`. To use `verify --brief`, put the same object under `critical` in the placement brief. Read each path’s `shape` result in `check/critical.json`. These measurements are report-only and leave the existing critical and native verification gates in effect.

The report follows the shortest explicit saved trace-and-via centerline from pad-connected trace points, breaking length ties by via transitions. Equally ranked distinct centerlines leave the shape unmeasured. Consecutive same-direction tracks within the angular tolerance form one straight leg, including the first and last pad escapes. A turn is positive for left and negative for right when viewed from the front while following the declared start-to-end direction. Two opposite turns form a short counterturn when their intervening leg is shorter than the declared limit.

Vias and arcs end a straight span. Vias contribute transitions, and arcs contribute curved length. Frame alignment divides the length of straight segments that match any supplied frame by all measured straight length on the named path. It counts each segment once and reports `null` for the percentage when no straight length is measurable.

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

Tweakie checks the staged baseline and each candidate after fresh zone fills. If a batch fails, it splits the links in their declared order and checks smaller batches against the last accepted board within the routing time budget. Read `route-frames.json` for batch outcomes, exact copper UUIDs and the native pad witnesses for connectivity regressions. Use KiCad 10 when comparing pad groups through copper planes.

Exit 0 means the saved output connects the requested pads. Check `remaining_opens` before treating it as a finished board. An inherited plane warning still makes the run incomplete. Exit 2 can return a checked partial board at the reported `board` path. Pass `--brief` to recheck the original mechanical and critical constraints and use `route` for the remaining joins.

## Straighten generated tracks

Use `tweakie straighten BOARD --plan PLAN --brief BRIEF --out NEW_DIR` to simplify named, unlocked track stretches selected from a generated-copper receipt. It keeps existing contact points and verifies the refilled copy. The [straightening guide](STRAIGHTEN.md) shows how to build a hash-bound plan from `route` or `route-frames` output and recover from blocked spans.
