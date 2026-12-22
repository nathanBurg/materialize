# OrcaSlicer preset changes

materialize copied and modified presets from OrcaSlicer 2.4.2
(`resources/profiles/BBL`). The presets remain [AGPL-3.0-only](LICENSE).
Dates below are Git author dates.

- 2026-11-03 Flattened the X1 Carbon and A1 machine, Standard
  process and Bambu PLA Basic presets by merging parent settings and removing
  `inherits`. Added an empty entry to each process's `compatible_printers`
  list so OrcaSlicer accepts externally loaded settings.
- 2026-11-17 Flattened the P1S machine and Generic PLA presets.
  Derived the P1S Structural process from the flattened X1C Standard process
  with six walls, 1.2 mm top and bottom shells and 50% gyroid infill.
  Added `materialize_provenance` to all three new files.
- 2026-11-18 Documented Linux host library requirements in
  the README. No preset settings changed.
