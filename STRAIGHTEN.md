# Straighten generated tracks

Run `tweakie straighten BOARD --plan PLAN --brief BRIEF --out NEW_DIR` to replace explicitly selected stretches on a copy of a routed two-layer project. The command keeps each stretch on the same net and layer, at the same width, with the same two endpoint coordinates and retained copper contacts. It copies the schematic, project rules and local libraries. Supply the original brief to repeat its mechanical, critical-path and routing-quality checks, including any full-path layer, length, via and reference-plane limits.

Each named stretch lists the UUIDs of an unlocked, single-width chain of straight tracks. Select an interior chain between unchanged pad escapes, vias, branches or width transitions. Use one or two local frames, either a KiCad angle in degrees or a footprint reference. Set `max_length_mm` to cap the replacement centerline within the selected stretch. The command considers in-frame axes and 45° diagonals, tries fewer corners, better frame alignment and shorter length in that order, and never lengthens the stretch beyond coordinate rounding. See `tweakie schema --kind straighten`.

## Select copper from a routing receipt

The generated-copper allowlist is caller-declared and bound to the exact input PCB SHA-256. A UUID and board hash establish the selection's identity. The caller establishes the source of the generated copper from a matching routing receipt. Verify the saved PCB and the receipt hash agree before constructing a plan.

For `route-frames`, read the board path from `run.json` at `.board`. In `route-frames.json`, use `.accepted.verification.hashes.project_files[PCB_FILENAME]` for the board hash. Choose a `.links[]` entry with status `routed` and use its `copper_uuids` along with its `net`, `layer` and `frames`. Name the scope after the corresponding `start` and `end` pads. This gives a complete initial plan for one admitted link. Set `link_index` to that link's zero-based index.

```sh
run=runs/monitor-frames
link_index=0
board=$(jq -er .board "$run/run.json")
jq -e --arg pcb "${board##*/}" --arg receipt "$run/route-frames.json" \
  --argjson index "$link_index" '
  .accepted.verification.hashes.project_files[$pcb] as $hash |
  .links[$index] | select(.status == "routed") |
  {provenance: {board_sha256: $hash, source: $receipt, generated_track_uuids: .copper_uuids},
   stretches: [{name: "monitor sense link", net, layer, frames, track_uuids: .copper_uuids}]}
' "$run/route-frames.json" > straighten-plan.json
tweakie straighten "$board" --plan straighten-plan.json --out runs/monitor-straighten
```

For `route`, use `.board`, its basename in `.verification.hashes.project_files` and `.routing` from the top-level `run.json`. Read that `routing.json`. Match its `.selected` session filename to `.checked_candidates[].session` and require that candidate's `.verification.hashes.project_files[PCB_FILENAME]` to match the output PCB. Read `generated-copper.json` beside that candidate's `.verification.report`. This directory follows the finally selected native check, including accepted stub cleanup. A `.selected` value of `baseline` has no new copper inventory. If the run combined retries, use the receipt for the specific admitted stage that generated the chosen tracks and check the same UUIDs remain on the final board.

Use `tweakie inspect "$board" --copper-net 'EXACT_NET' > copper.json` for current track UUIDs, kinds, layers, widths, lock states and endpoints. The report includes the selected board SHA-256. Intersect the imported receipt UUIDs with the inspect entries for unlocked tracks on the intended net and layer. Trace the chain between the intended anchor coordinates using `start_mm` and `end_mm`. Put those UUIDs in the named stretch's `track_uuids` and cite the receipt in `provenance.source`. A `route` receipt can contain vias or arcs, so only entries with kind `track` belong in `generated_track_uuids`.

## Review the checked output

Read `straighten.json` for each span's before and after geometry, accepted UUID delta, and the witnesses for rejected alternatives. A stretch that touches a retained object in its interior reports `protected_junction` and the object's UUID. When available, `suggested_stretches[].stretch` supplies smaller explicit UUID scopes that passed geometric preflight. Copy one of those rows into a new plan for the matching board. For a fresh, accepted output copy, use the provenance from its `next-plan.json`. The suggested geometry still needs a new refill and native check.

The command refills the baseline and each checked candidate. It admits a replacement only after preserving the native connectivity partition of retained pads, vias and tracks through the new fill, protected board records, project rules, open count, mechanical checks and any supplied limits. KiCad 10 is required for native copper-zone connectivity comparisons.

Exit 0 means the plan completed and the saved board passed the full checks. Exit 2 can still return a verified board at the report's `board` path. It can include earlier accepted stretches and can retain existing opens. A candidate timeout emits `timeout` and publishes the last verified copy. Use the returned `next-plan.json` with that exact board to resume. After a successful pass the same plan may report `no_improvement`, or show that simpler alternatives remain blocked with `no_checked_improvement`. Both outcomes retain the existing copper. Always inspect the saved PCB hash and the verification counts.
