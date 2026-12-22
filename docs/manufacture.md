# Machining export

Phase 1 turns a finished build123d part into a bundle a shop can read. The
part is still prototyped on the printer first. STL and 3MF export is
unchanged. This step does not call a vendor, upload a quote, or place an
order.

The geometry does not carry threads, tolerances, or which faces matter.
Those are declared in the design, next to `make_part`.

## Declare a process spec

A plate (DXF). `process_spec` is called with the same `--set` values as
`make_part`, so the stock thickness can follow a parameter. A module that
does not need parameters can assign a `PROCESS = ProcessSpec(...)` constant
instead. `process_spec` wins when both exist.

```python
from materialize.manufacture import ProcessSpec

PART_NAME = "frame_plate"

def process_spec(thickness: float = 3.0, **_params) -> ProcessSpec:
    return ProcessSpec(
        process="plate_cutting",          # or "cnc_milling"
        material="6061-T6 aluminum",
        stock_thickness_mm=thickness,
        finish="deburred",                 # free text: as_machined, bead blast, ...
        threads=(),                        # ThreadSpec(thread="M3x0.5", depth_mm=4.0, kind="tapped")
        tolerance_notes=("Mounting-hole pattern within ±0.1 mm.",),
        critical_faces=("top", "bottom"),  # names, not geometry queries
        notes=("Corner holes are M3 clearance, not tapped.",),
        design_id=PART_NAME,
        design_version="1",                # omit to record the git sha
    )
```

`kind` is `tapped` (a thread cut into a hole in this part) or `threaded`.
`depth_mm` is the thread depth. The solid should carry the drill, not the
thread. The exporter does not try to guess which cylinder the callout
belongs to.

Model a milled part with +Z as the spindle, standing on z = 0. Model a plate
as one extrusion of the stock thickness. A Z-up plate keeps its XY coordinates
in the DXF. Any other thickness direction is projected onto the plate plane
at 1:1, with no scaling.

## Generate a bundle

```bash
python -m materialize manufacture examples/frame_plate/part.py --out jobs/frame_plate
python -m materialize manufacture examples/optics_mount/part.py --out jobs/optics_mount
```

The command prints one JSON object. Warnings are in that object and in the
manifest. They do not fail the export. `--rules` points at another TOML file.
`--schema AP242` asks for AP242 on a milled part; the default is AP214, and
AP242 is refused when this OCCT build cannot round-trip it. Plate parts have
no STEP schema.

Outputs, under `<out>/manufacture/`:

| Process | Geometry | Manifest |
| --- | --- | --- |
| `plate_cutting` | `profile.dxf` | `manifest.json` |
| `cnc_milling` | `model.step` | `manifest.json` |

`profile.dxf` is 1:1 millimeters (`$INSUNITS` 4). `OUTLINE` is the outer
contour, `CUTOUTS` are internal profiles, `HOLES` are circles. Contours are
closed. A part that is not a constant-thickness extruded plate is rejected,
including a bend, a draft, or a pocket. Bent sheet metal is out of scope.

`model.step` is one closed valid solid, millimeters, AP214 unless you asked
for AP242. The file is checked by reading it back and comparing the volume
and the bounding box with the source solid.

The manifest records the process, material, stock thickness, finish, units,
design id, design version, git sha, geometry file hash, the declared threads,
tolerance notes, critical faces, other notes, warnings, and the generation
time. The manifest does not hash itself.

With a storage backend (`local`, `s3`, or `r2`) selected by `storage.backend`
in `materialize.toml` or overridden by `MATERIALIZE_STORAGE`, the bundle goes
to the base store under this key:

```text
parts/<git-sha>/<design-id>/manufacture/<geometry-sha256[:12]>/{profile.dxf|model.step,manifest.json}
```

That is next to the print files under `parts/<git-sha>/<design-id>/`. The
geometry object is content-addressed. Publishing the same bytes again does
not duplicate them. `manufacture` does not change `model.stl`, `model.3mf`,
or the print `model.step`, and it does not move the job status.

## Sanity checks

Limits live in `materialize/manufacture/rules.toml`. Edit that file, point
`MATERIALIZE_MANUFACTURE_RULES` at another one, or pass `--rules`. There are
no vendor profiles.

Warnings, not failures. If a check raises, the bundle still gets its STEP or
DXF and the manifest records `check.failed` with the error.

- Plate: hole diameter against stock thickness, the width of an internal
  slot or other cutout against that same limit, and hole or cutout distance
  to the outer edge.
- CNC: sharp internal vertical corners (a corner with no tool radius, or a
  fillet smaller than the configured radius). The spindle is +Z.
- CNC: thin walls or floors. Parallel planar faces are measured, and so is
  the wall between two coaxial cylinders, such as a bored tube. A real wall
  thinner than 0.05 mm still warns. Faces closer than 0.0001 mm are treated
  as touching and are ignored.
- A tapped metric callout (`M3` or `M3x0.5`) warns when no cylindrical hole
  is within 0.15 mm of the tap-drill diameter, major minus pitch. The pitch
  is the one written in the callout, or the ISO coarse pitch when the
  callout is only `M3`. This runs for both processes.
- CNC: the part is taller along Z than the declared stock.

A plate whose measured thickness is not the declared stock is rejected. That
is a hard error: the DXF would be a different part.

These cases are left as TODOs in `materialize/manufacture/checks.py`, with
no heuristic standing in for them:

- Internal corners that are not vertical about +Z. The spindle axis is +Z,
  and a different setup is a later input.
- Thin regions that are not parallel planes or coaxial cylinders. That
  includes drafted ribs, freeform surfaces, and a gap whose closest points
  fall inside a hole.
- `threaded` callouts. Those are an external thread, or a thread cut in a
  later operation, and they are not matched to a boss. A tapped callout that
  is not a metric `M` size warns as `cnc.thread_unchecked` instead of being
  guessed from the name.
- A plate cutout with fewer than four sides, such as a triangle. It has no
  pair of non-adjacent edges, so its width is not measured.

The two examples are a 3 mm frame plate (`examples/frame_plate`, DXF) and a
6 mm optics mount with a filleted pocket and a declared M3 tap
(`examples/optics_mount`, STEP). Both are 6061-T6. Generated copies of those
bundles are in `docs/evidence/`. The checked-in manifests use a fixed
generation time and a placeholder Git SHA of 40 zeros. A normal run records
the current time and the current Git SHA.

## Assembly review

A machining bundle is the shop handoff for one part. Before testing or
review, a subassembly that includes that part needs the assembly manual in
[assembly.md](assembly.md). A geometry change in this bundle still has to
re-render the affected manual steps and check sequence, insertion paths,
retainers, and tool access.

## Later phases

Phase 2 adds drawings (orthographic views, a section, dimensions) and a
richer rules engine: hole charts, bend allowances once bends exist, and rule
packs that are still not tied to one vendor.

Phase 3 adds parametric sheet metal with bends (an unfolded DXF plus bend
lines) and turning as a third process, for round stock. Vendor upload and
ordering stay out of both phases until a shop API is an explicit decision.
