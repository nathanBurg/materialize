# Local print tracker

**Agents must run `materialize prints left --json` before saying anything about
remaining prints.** If it fails, report the error. Missing requirements do
not mean the project is complete.

Run these commands in the CAD project. The tracker uses the directory of
the nearest `materialize.toml` up to the Git root. Without that file, run
from the project root because the current directory is used. Commit
`prints.json` in the project repo along with manual changes. Read commands
do not create files. These commands skip trajectory uploads and contact
neither the printer nor storage services.

## Requirements and planning

The tracker reads all `assemblies/*/manual/manual.md` plate tables on each
command with the same parser as `materialize check`. Each comma-separated
occurrence counts once. For example, this requires two clips and one pin.

| Plate | Assembly | Parts |
| --- | --- | --- |
| 01 | carriage | clip, clip, pin |

If there are no plate rows, declare counts in the tracker with
`materialize prints require clip 2` and `materialize prints require pin 1`.
Repeating a declaration replaces that count. Manual rows take precedence
over all declarations. The tracker does not execute CAD modules.

A manual defines demand. Plan each physical attempt explicitly, using
a unique ID. A replacement can supply a subset of a manual plate. Parts
from distinct groups cannot be mixed unless they share a manual plate.

```sh
materialize prints plan 01 clip=2 pin=1 --revision r3
materialize prints set 01 sliced
materialize prints set 01 held --by Jo --reason "Check pin clearance"
materialize prints left
materialize prints set 01 sliced
materialize prints set 01 gated
materialize prints set 01 printing
materialize prints set 01 done
materialize prints status --json
```

## Record outcomes

The queue records decisions. It grants no approvals and starts no prints.
Record `gated` after the required checks and approvals. The gateway job
and printer status do not identify a tracker attempt. The person or
automation managing the print must call `prints set ID printing` after a
successful start. On confirmed FINISH call `prints set ID done`. On FAILED
call, for example, `materialize prints set 01 failed --reason "Bed adhesion"`.
A watch timeout alone does not establish failure.

| From | Allowed next states |
| --- | --- |
| planned | sliced, held, superseded |
| sliced | gated, held, superseded |
| gated | printing, held, superseded |
| held | its previous state, superseded |
| printing | done, failed |
| done, failed, superseded | none |

Held requires both `--by` and `--reason`. Failed and superseded require
`--reason`. Plan a fresh ID for a retry. Done credits every supplied copy
once. Failed and superseded record the attempt quantities and reason
without changing good stock. The optional plan revision applies to all
parts on that attempt. Omitted revisions are stored as JSON null.

## Breakage and reprints

Report copies previously counted as good. Use the revision of the discarded
copies if known. Each command below removes one good clip.

```sh
materialize prints broken clip 1 --reason "Cracked during assembly" --revision r3
materialize prints broken clip 1 --reprint --reason "Fit changed" --revision r3
materialize prints plan 01b clip=2 --revision r4
```

Breakage counts as failed. With `--reprint` it counts as superseded.
Reports cannot exceed good stock. Needed is required minus good, floored
at zero. Spare copies absorb losses first. Planned supply never reduces need.

`status` lists all parts and plates. `left` lists only positive needs and
every plate except done, including held plates with the holder and reason.
Failed and superseded attempts stay visible even after a successful retry.
Both reports accept `--json` for maps keyed by part and plate ID under
`parts` and `plates`. Part rows include counts and individual `losses`.
Updates return JSON.

## Project file

The initial shape is `{"required": {}, "plates": {}, "losses": []}`.
Only fallback requirements, plate records and reported losses persist.
Inventory is recomputed on read. Keep past attempts when editing the file.
A writer exclusively creates `prints.json.tmp` beside the file, validates
the change and atomically replaces `prints.json`. If interrupted, inspect
any leftover staging file and confirm no writer is active before removing
it. The local file adapter is separate from the counting and transition
rules. There is no sync.
