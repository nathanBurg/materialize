# Part and slice IDs

A slice gets its own ID, `PART-REV-SLICECHK`, for example `AB-A-7K3QMZ`, when you run `id issue` on it. The ID resolves to the CAD commit, the exact model, and the slice settings, so a photo of a print maps back to what made it. Marking the ID into the geometry waits for the marking coupon results (`examples/marking_coupon`). Nothing here changes a part's shape yet.

## Format

| Segment | Meaning |
| --- | --- |
| `PART` | 2 to 4 characters. Assigned once per part in the registry and never reused. |
| `REV` | 1 character CAD revision, set by the part as `PART_REV`. |
| `SLICE` | 5 characters of `sha256(cad_commit + "\n" + settings_hash)` in base 30, least significant digit first. |
| `CHK` | 1 check character: a Verhoeff-style check over PART, REV, and SLICE (the dihedral group of order 30, one glyph per element). |

The alphabet is `23456789ABCDEFGHJKMNPQRSTVWXYZ` (no `0 1 I L O U`). Hyphens are separators only. The same part, revision, commit, and settings always give the same ID. A different commit or settings gives a different `SLICE`. If a different pair lands on a taken ID, the new one gets a `SLICE` one character longer (it starts with the shorter one) and the registry records it. Nothing is overwritten.

`settings_hash` is the sha256 of the slice's canonical settings: the sha256 of the sliced `model.3mf`, the printer, the sha256 of each pinned Orca profile (with overrides applied), process overrides, bed type, Orca version, and declared bosses. Because it covers the model, different build parameters or geometry at one commit never share an ID. Estimates and warnings are not part of it.

The check character catches every single wrong glyph and every swap of two neighbouring glyphs, including a swap with the check glyph itself. The tests assert zero misses exhaustively. A lost glyph in a standard ID (2 character code, 5 character slice) always breaks the form. An added glyph in the code or slice can still be a legal longer ID, and about 3.4% of those insertions still parse. For longer codes and slices, a dropped or added glyph is caught about 29 times in 30.

## Commands

```bash
python -m materialize id assign actuator_block            # code AB, from the name; or --code AB
python -m materialize id issue jobs/actuator_block        # after slice: issue this slice's ID
python -m materialize id resolve AB-A-7K3QMZ              # check the ID and show its record
python -m materialize id ls --part actuator_block
```

`id issue` needs a sliced job whose `model.3mf` has not changed since the slice, and whose part module has not changed since the build. The commit recorded in the registry is the one stored in `job.json` at build time, not HEAD at issue time. A build whose part module does not match `HEAD` records no commit, and `id issue` then asks you to rebuild it from a clean commit. It also needs a clean worktree (or `--allow-dirty`) in the git checkout that holds the part module, not the current directory. It takes `PART_REV` (required) and `PART_CODE` (optional) from the part module, writes the ID to the job as `part_id`, and `publish` copies it into the slice `meta.json`. Starting a slice clears the job's previous slice record and `part_id`, so run `id issue` again after every slice.

## Registry

The registry is in the artifact store, so it needs a configured storage backend (`config storage`): a local root, or S3/R2 when the project uses it. Each record is its own create-only object:

```text
ids/parts/<CODE>.json      code -> part name
ids/names/<part>.json      part name -> code
ids/issued/<ID>.json       id, part, code, rev, cad_file, cad_commit, settings_hash, artifacts, issued_at
```

`cad_file` is relative to the repo. `artifacts` holds the sha256 of `model.3mf` and the gcode at issue time. The convention is one repo and one store per project, so codes are unique within a project's registry. Local records are written to a temporary file and linked into place, so a reader never sees a partial record. The local store needs a filesystem that supports hard links (`os.link`). S3 and R2 use a create-only write (`If-None-Match`), which needs boto3 1.35.2 or newer and a backend that honours it. `materialize doctor` checks that, and the first `id issue` on an S3 or R2 store probes it again.

## Declaring an ID on a part

```python
PART_NAME = "actuator_block"
PART_CODE = "AB"
PART_REV = "A"
PART_ID = "AB-A-7K3QMZ"      # optional: the ID issued for the slice you are printing
MARKING = {"text_height_mm": 4, "depth_mm": 0.4, "style": "deboss"}   # optional hook; plain text, read by OCR
```

The IDs depend on the commit, so a part declares `PART_ID` in a commit after the one it was issued for. The gate is opt-in. `check` validates a part that declares any of `PART_ID`, `PART_CODE`, `PART_REV`, or `MARKING`; a part that declares none of them is not checked. Applying it to every part is deferred until marking ships, because marking is what makes every part carry an ID.

For a declaring part, `check` validates `MARKING` on its own, an empty `PART_ID` (which is an error, not "undeclared"), the format and check character, agreement with `PART_CODE` and `PART_REV`, and that the registry has the ID for this part. When `PART_ID` is declared, it also fails if no store is configured. Slice QA also requires that the ID's settings hash equals this slice's, which means the same model and settings. A build123d or Open CASCADE (OCC) upgrade can change the tessellated mesh, so a declared ID will then fail slice QA with a request to issue a new one. `MARKING` is validated and kept for the marking step; production values come from the coupon.
