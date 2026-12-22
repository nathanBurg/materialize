# Factory playbook

This is the design, print, and review practice for materialize. An agent that only has the repo follows these rules. Each section says what to do and why it is here.

Checkable rules run as `python -m materialize check <module>` and as tests. A finding with severity `error` makes `check` exit 1. `build` runs the same check and stops when it fails. `approve` accepts a design or a slice only when that check passed for the current module hash. A check recorded against a different hash does not count.

## Three stages

Build in this order.

1. **Make it work.** One assembly, one plate, a manual that lists the same parts as the CAD, and a part that builds.
2. **Make it work well.** Heat-set bosses, purchased-part keep-outs, a watertight mesh, the overhang scan, and hole perimeters in the gcode all pass.
3. **Scale.** Further assemblies each land in their own pull request. Snapshots and trajectory logs keep the earlier commits available to the next run.

A later stage does not skip an earlier one. A plate full of unfinished parts is not scale.

## CAD

Parts are written in build123d. OpenSCAD meshes are acceptable when a project already has them. `CAD_BACKEND` set to Onshape, Fusion, or SolidWorks fails `check`.

Each CAD project lives in its own git repo, started with `materialize init`. The materialize repository is the tool. Project CAD, parts, jobs, slices, and manuals stay in the project repo. Programmatic CAD stays in that repo, so a later run can rebuild the same solid from `part.py`. A model that lives only in a hosted CAD account does not.

## Printer

Slice on the profile for the machine that will print the part.

This repo ships Orca presets for the P1S, the X1 Carbon, and the A1. A part that must print on one of those machines sets `TARGET_PRINTER` to `p1s`, `x1c`, or `a1`. `materialize slice` fails when `TARGET_PRINTER` and the active profile differ.

`MATERIALIZE_PRINTER` selects the preset (`x1c` is the code default, also `p1s` and `a1`). `PRINTER_MODEL` is the gateway protocol (`p1` for a P1S) and is a different setting. The default bed is a textured PEI plate.

## Plates

Print by assembly. A plate groups the parts that mate into one assembly. The plate table in the manual is:

```markdown
| Plate | Assembly | Parts |
| --- | --- | --- |
| 01 | carriage | carriage, wheel |
```

`check` fails when one plate lists more than one assembly, or when a plate has no parts. Packing leftover parts onto a plate to fill the bed mixes assemblies and makes the manual lie about what gets printed together.

One pull request per assembly. Stacked pull requests are fine. The manual and the CAD change in the same commit.

## Assembly manual

The manual is the source of truth for plate grouping and assembly order. When the CAD changes, the manual changes with it. `check` compares the manual with the assembly's actual components (`make_assembly()` children) and with the plate table. `PART_NAMES` is only used when the module does not build an assembly. A plate that lists a part the assembly does not contain, or that omits a component, fails.

Write it in the Prusa style:

- a plate table
- numbered steps
- each step lists `parts`, `fasteners`, `tools`, `glue`, `inserts`, `new`, and `insertion`
- `new` names the parts introduced in that step
- `insertion` is the direction the new parts move (for example `+Z`)

A step that cannot be assembled from the current parts sets `reachable: no`. That finding blocks review. `init` writes a manual with these fields.

## Seats, mates, and datums

Seats, mates, and datums get their own tests. A section view is not a test. Each seat, mate, and datum has an independent check that the geometry meets the drawing, and that check does not reuse the code that built the feature.

## Heat-set inserts

Bosses come from `materialize.components.heat_set`. The catalog starts with M3 (`INSERTS["M3"]`). The boss and the checker share one `InsertSpec`:

- hole diameter under the insert outside diameter, so the plastic grips the knurl
- depth = insert length + about 1 mm of melt
- boss diameter at least 1.5 times the insert outside diameter across (7.5 mm for the M3 catalog insert). The radial wall is the plastic between the hole and that diameter
- a center dimple so the insert starts on axis

`check` reads the `InsertSpec` from `insert_bosses()` and audits `make_part()`, not the solid `insert_bosses()` returns. The audit checks bore diameter and wall thickness around the full circumference, plus the dimple and that the hole does not break through. A thin wall on one side, a missing dimple, a closed hole, a bore that is the wrong diameter, or a hole that breaks through the boss is an error. Add the next thread size to `INSERTS` and cover it with the same audit.

## Bearings and glue

Bearings press in after printing. A module that sets `PRESS_IN_PRINT = True` fails `check`.

Glue is for joints that will not need service. A module that lists `GLUED_SERVICE_JOINTS` fails `check`. A joint you expect to open stays mechanical.

## Purchased-part keep-outs

Cameras, ribbons, bearings, rings, and inserts occupy space from their datasheets. Model that envelope as a body from `keep_outs()` and include it in the clearance test before cutting a pocket around it.

`clearance` runs an all-pairs intersection of part solids and keep-out solids. Keep-outs are not checked against each other. Each name in `PURCHASED_PARTS` needs its own keep-out, labeled with that name. One keep-out does not cover a second purchased part. A clearance result that ignored those bodies does not pass.

## Mesh before slicing

`build` welds vertices (a tolerance merge, same shape) and then requires one watertight shell before it writes `model.3mf`. An open edge or a second shell raises `CommandError`. Orca has filled small holes when the slice mesh was a pile of unwelded patches. The CAD solid was already one body. The export has to match that.

## Overhangs, floating features, and ceilings

On a supports-off plate, no feature starts above the bed unless it is self-supporting at 45 degrees or a narrow bridge. A bridge is a short span of at most 5 mm whose long span is at least twice that, and it is supported at both ends. A cantilever, or a span with nothing under either end, is not a bridge.

The scan reads a mesh in print orientation: Z up, the bed at Z = 0. Downward faces steeper than 45 degrees from vertical, whose lowest vertex is above the bed, are clustered. A cluster with a hole in it (more than one boundary loop) and at least 10 mm^2 is an internal ceiling. That case failed in print as a thin lid with holes over a cavity, and a to-bed cantilever rule missed it. A floating island whose underside starts above the bed fails the same scan.

The watertight check and the overhang scan run by default on `make_part()` (or `print_mesh()` when that is defined). Skipping them requires a recorded reason:

```python
CHECK_OPT_OUT = {"print": "modeled around the origin, not seated on the bed"}
```

An empty reason does not opt out. `check` reports the reason in `opt_outs`.

## Hole perimeters after slicing

After a slice, when the part defines `HOLES` or `SOLIDS`, or the job has `features.json`, the gcode is checked before the job is marked sliced. The QA result is stored with the gcode sha256. `approve slice` requires that result to be a pass for the exact file hash. A file that exists, or a pass recorded for a different hash, is not enough.

- `HOLES` entries are `{x, y, radius, z, kind}` in part coordinates. `kind` can be `hole`, `counterbore`, `pocket`, or `recess`. Add `depth` (or `z0` and `z1`) when the hole spans more than one layer.
- The slice reads the arranged placement from the 3MF and transforms those coordinates onto the bed before comparing them to the gcode.
- A hit is extruding moves only (E increasing). The loop has to be nearly closed, and it has to show up on every layer of the hole's span. A move with no E, a short arc, or a loop on only one layer of a deep hole does not count.
- `SOLIDS` entries use the same shape. A perimeter there means the slice cut material the CAD kept, and the job fails.

A mesh that still shows the hole is not evidence the slice kept it.

## QA before a pull request is ready

Run the repo checks and report the results in the pull request:

```bash
python -m pytest
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
```

Fix findings first. A watertight failure, an interference, a manual mismatch, an overhang, or a missing hole perimeter blocks the pull request the same way. GitHub Actions runs a short gate on pull requests and on pushes to `main` (`cargo test`, Clippy, and `pytest -m "not slow"`). That gate does not install CalculiX and does not slice. A manual `workflow_dispatch` of the `ci` workflow only builds the worker image and slices. Before review, run `scripts/check-local.sh`. That local run is the record for FEA, real Orca slices, and example slices.

Nothing is reported ready until an independent Materialize QA pass says PASS. The person or agent who designed the part does not give that pass.

Do not merge unless the owner says so.

## History

Two stores stay separate, and each can be turned on with its own bucket or root. The artifact store holds published parts and slices (`publish`, `pull`). The progress history holds per-commit snapshots and agent trajectory logs, which is how a later run sees the design that led to the current part. `init --hook` opts in to a snapshot after every commit. Commands and key layout are in [storage.md](storage.md) and [trajectory.md](trajectory.md). The agent skill is [skills/materialize/SKILL.md](../skills/materialize/SKILL.md).

## Functional verification

A part that must move, flex, clamp, or snap declares that job on the module as `FUNCTIONS` (a list of `FunctionSpec`) or as `functions()`. Geometry, interference, and a clean slice do not show that the part can do the job. A split collar can pass all three checks and still have tabs too stiff for the screw to close.

`python -m materialize verify <module>` and `materialize build` run the check. `build` writes `verify.json` next to the other job files. A failure exits non-zero, and `materialize check` reports the same reasons. Nothing is sent to a cloud solver.

A compliant clamp is meshed from `make_part()` (STEP, then Gmsh, then CalculiX `ccx` quadratic C3D10 tets). The screw load is pressure on the head bearing annulus around each clearance hole and pressure on the hole wall. It is not a point force on a picked node. The ring is held by symmetry only. Nodes on the back wall at y = 0 have no Y motion, nodes on the z = 0 midplane have no Z motion, and the empty solve pins one back-wall node in X. A contact solve leaves X to the tube, because an X pin on the back wall also stops that wall springing and the support then carries load. The net reaction on these nodes is reported. It should stay near zero, since the screw load is internal. A rigid patch on the outer crown is not used: that patch was grounded while the tube was also grounded, so it carried hundreds of newtons and the peak grew as the mesh was refined. The gap is the median distance between the two tab faces, and the hole wall is not part of that measurement. One empty elastic solve is scaled to the displacement that closes the gap. That number is only how hard the empty collar is. Stress in the `.frd` file is nodal. The fillet value is the 90th percentile von Mises on the nodes of the tab-root elements, excluding the gap-face nodes once those faces are held on the midplane. The peak is the maximum nodal value and its coordinates. Declared length, width, thickness, and gap are not the geometry. They feed a beam pre-check that is reported and is not the verdict. Flexures, snaps, and press fits still use the beam formulas.

The tube outside diameter comes from the spec. Tabs meeting is not grip. The bore radius is the median radius of the inner surface that wraps the circle. Interior nodes of the wall are ignored, because they sit at every radius. A relief patch is a surface too, but it does not wrap the circle, so the fullest radius bucket is not the bore. The radius is that median, not a bin center. The screw is applied at the real preload with the tube present, not capped at the empty-gap closure force. Bore nodes that would pass through the tube are held on its surface by an active set, and released if the reaction would pull on the plastic. The contact is compression only. Tab faces that would pass through each other are held the same way. The normal force is the sum of the bore reactions after each one is projected onto the outward radial direction of that node. The `.frd` reactions are global, so a component index is not a radial force. Grip, the axial holding force the gate compares with `required_grip_n`, is that normal force times `friction`. Holding torque is the grip times the tube radius. Friction is not applied a second time.

The spec declares `required_grip_n` or `required_torque_nmm`, and `friction`. A tube with neither requirement is an error. `bore_tolerance_mm`, when set, is a declared diameter tolerance and is solved in both directions: extra clearance, and interference. When it is omitted it is not filled in. There is no leftover printer-bore allowance. `tube_tolerance_mm` defaults to 0.05 mm and is solved both ways, as extra clearance and as interference. A node already inside the tube is pushed out to the surface. The check solves the nominal fit, the loose fit, and the tight fit. It fails if the fillet exceeds the allowable, if the process-zone stress exceeds the allowable, if the tabs meet before the bore grips, or if the support reaction exceeds 5% of the tube's compressive normal force. An absolute newton limit on that reaction trips on a fine mesh while the contact force is unchanged. The 0.8 mm relieved mesh put 15 N into the supports, which is 2.2% of its 676 N contact force, so a 2% line is inside that noise. Five percent still flags a support that is carrying the screw load. The old grounded crown was about 18% of the contact force. The process-zone stress is the volume-weighted mean von Mises of elements whose centroids lie between 1 mm and 2.5 mm from the ring-to-tab corner line. That line is a sharp re-entrant edge, so the nodal value on it does not converge, and a band that still touches the edge does not either. For PLA the process-zone length L = (1/pi) * (K_Ic / yield)^2 is about 1 mm (K_Ic near 3 MPa m^0.5, yield 50 MPa). The band is L to 2.5 L. It is a material length, not a number chosen to pass. Elements that touch a support node or a contact node (the tube or the tab stop) are left out. The raw nodal maximum is still reported, and it is not the gate. `friction` defaults to 0.25 as an assumption for dry PLA on a smooth tube. Published PLA friction spans roughly 0.1 to 0.4. It is not a measurement of this part, and it is not screw-head friction. Grip is compared only when `measured_bore_diameter_mm` and `measured_slot_gap_mm` are both set. Otherwise the grip status is unverified and the result is not a pass, even when the elastic holding force is above the requirement. A verified result is an elastic estimate at the measured fit. Screw-head friction and creep are still not measured, and the report says so.

Screw preload is `F = T / (K * d)`. `T` is the installation torque, `K` is the dry-thread torque coefficient (0.2), and `d` is the nominal diameter. The default is an M3 (`d` = 3 mm) at `T` = 0.2 N*m, so `F` is 333 N. That is a firm small-driver twist. The steel proof torque, about 1.3 N*m, would crush PLA and is not used. Screw-head friction is not in the model, so 333 N is an upper bound on clamp force. `thickness_axis = "z"` is flagged as bending across layers and fails on its own. An in-plane bend is compared to the in-plane allowable. If `ccx` or the gmsh Python module is missing, the check raises an error that names the missing tool. The tests skip with that reason instead of failing. The continuum tests are marked `slow` and are skipped on GitHub's fast gate; CI does not install `calculix-ccx`. They run in `scripts/check-local.sh` and on a machine that has `ccx` and gmsh on `PATH`. `calculix-ccx` and `gmsh` are in `tools/apt-packages.txt` and the worker image installs that list.

The spec names the kind, the load path, the material (`pla`, `petg`, or `pet-cf`), the print orientation, and `thickness_axis`. Kinds:

- `compliant_clamp`: `screw_diameter_mm`, `torque_nm`, and `torque_coefficient` set the preload. The solid, including the ring and the screw holes, is `make_part()`.
- `flexure`: deflection under `load_n` must reach `min_deflection_mm` and stay inside the allowable stress. The report includes the fatigue margin, allowable stress divided by the working stress.
- `snap_fit`: insertion strain stays under the allowable strain, and the seated arm still provides `retention_force_n`.
- `press_fit`: diametral interference over the diameter, as hoop stress, stays under the allowable.

`thickness_axis` is the direction through the bending thickness. `z` means the feature flexes across layers. That fails the check. Print the thickness in the XY plane so the bend loads the perimeters.

Consider a split collar with a 20 mm bore, a 4 mm wall, and 8 mm tabs drilled for an M3 screw. On the 1.4 mm C3D10 mesh, 10.2 N closes the empty collar’s 1.2 mm gap. With a 20 mm tube in place, the tabs stay apart even at 333 N preload. The fillet and process-zone stresses both fall below the 33.3 MPa limit. Multiplying the 3418 N bore reaction by an assumed friction coefficient of 0.25 gives an estimated 854 N of grip. Even with that estimate, `verify` leaves grip unverified until the printed bore and slot gap are measured.

The tube tolerance of 0.05 mm on the diameter is 0.025 mm of radius, solved both ways. There is no extra printer-bore allowance, so the loose case is only that 0.025 mm of extra clearance and the tight case is 0.025 mm of interference. Loose: grip 848 N, fillet 24.0 MPa, process-zone 15.9 MPa, support reaction 7.5 N, tabs do not meet. Tight: grip 1018 N, fillet 23.6 MPa, process-zone 15.2 MPa, support reaction 7.5 N, tabs do not meet. The tight process-zone stress is 4% under nominal. The old nodal gate had the tight case far under nominal (46 MPa against 56 MPa) because that node is singular. None of these is a grip pass, because the as-printed bore and the slot gap were not measured.

That elastic holding force does not match the print. The tabs on the real part could not be squeezed shut to tighten the tube. The model is missing the as-printed bore, a slot that may print partly closed, screw-head friction, and PLA creep. The strict xfail regression still asserts that the modeled grip is below 15 N, which this solve does not show, and it stays xfailed for that reason. A separate test asserts the unmeasured grip status is unverified and the result is not a pass. The geometry was not changed, and no tolerance was inflated to force a failure.

The relieved collar uses the same 28 mm split ring with longer, thinner tabs and a relief notch in the back wall. The notch is wider than the slot and leaves a 1 mm hinge. A notch only as wide as the slot does not change the stiffness, and that version was removed. The empty relieved collar closes at 2.9 N. The bore radius on this mesh is 10.0 mm, including at 0.8 mm, where a radius histogram used to pick the relief surface instead of the bore. With the tube and the 333 N preload the fillet is 49.2 MPa nominal, 39.7 MPa at the loose end, and 58.7 MPa at the tight end, all above 33.3 MPa, so `verify` fails on the fillet. The process-zone stress is 18.4, 15.0, and 21.9 MPa, under the allowable. Grip (friction times normal) is 147 N nominal, 123 N loose, and 194 N tight. The tabs meet at 14.6 N nominal, 12.9 N loose, and 16.9 N tight. The raw nodal peak on the nominal solve is 72.7 MPa at (23.29, -0.60, -1.48), on the tab contact edge, and it is not the gate. Support reactions are 4.4 N, 3.8 N, and 5.0 N. Grip is unverified here too. The solid was not changed.

Mesh convergence for the printed collar, empty-gap closure. Support reaction is the net force on the symmetry nodes at that closure:

| mesh mm | nodes | elements | closure N | fillet MPa | peak MPa | support N | peak location mm |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 2.0 | 11592 | 6292 | 10.5 | 0.76 | 9.3 | 0.4 | (-9.98, -0.65, -0.46) |
| 1.4 | 27734 | 16145 | 10.2 | 0.77 | 9.3 | 0.2 | (-10.00, -0.07, -0.82) |
| 1.0 | 62956 | 38684 | 10.3 | 0.73 | 9.4 | 0.3 | (-9.94, 1.07, 0.20) |
| 0.7 | 169159 | 110432 | 10.4 | 0.70 | 9.5 | 0.1 | (-10.00, -0.20, 0.37) |

Closure stays inside 10.2 to 10.5 N. The fillet stays inside 0.70 to 0.77 MPa. The peak column is the raw nodal maximum, not the stress gate. Support reactions stay under 0.5 N. The 1.4 mm mesh is what `verify` uses.

The loaded gate, 20 mm tube and 333 N preload, on both collars. The gated column is the process-zone mean. The peak column is the raw nodal maximum, which still grows under refinement on the printed collar and is not the gate. Grip is friction times the normal force. Bore radius is 10.0 mm on every row.

| collar | mesh mm | gated MPa | fillet MPa | nodal peak MPa | grip N | support N |
| --- | --- | --- | --- | --- | --- | --- |
| overbuilt | 1.4 | 15.9 | 24.0 | 62.3 | 854 | 7.5 |
| overbuilt | 1.0 | 15.1 | 22.4 | 79.7 | 855 | 23.7 |
| overbuilt | 0.8 | 14.7 | 22.7 | 97.9 | 856 | 11.4 |
| fixed | 1.4 | 18.4 | 49.2 | 72.7 | 147 | 4.4 |
| fixed | 1.0 | 18.6 | 50.3 | 78.0 | 156 | 3.0 |
| fixed | 0.8 | 18.1 | 48.0 | 74.7 | 169 | 15.1 |

From 1.0 mm to 0.8 mm the process-zone stress changes by 2.1% on the printed collar (15.1 to 14.7 MPa) and by 3.0% on the relieved collar (18.6 to 18.1 MPa). Both are under 5%. The nodal peak on the printed collar goes 62, 80, 98 MPa and does not converge. The relieved fillet stays near 49 MPa, above the 33.3 MPa allowable, on all three meshes. Support reaction stays under 5% of the contact force on every row. The largest share is the 0.8 mm relieved mesh, 15.1 N of 676 N, which is 2.2%.

## Adding a learning

A new rule arrives as a pull request that:

1. Adds the rule and the reason to this file.
2. Adds a check or a test when the rule can be decided from the CAD, the manual, the mesh, or the gcode.
3. Includes a known-bad fixture that fails and a known-good fixture that passes.
4. Reports the QA commands above.

Chat notes and bot memory are not the record. If a printed part teaches something, the playbook and a check are the update.
