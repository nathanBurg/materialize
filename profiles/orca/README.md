# Pinned OrcaSlicer profiles

OrcaSlicer 2.4.2 does not resolve `inherits` for files passed with `--load-settings` or `--load-filaments`. A leaf profile used that way slices with built-in defaults: a 200 by 200 mm bed, 200 C, and filament density 0, so the estimate is 0 grams.

`tools/flatten_profiles.py` merges each leaf with its parents from Orca 2.4.2 `resources/profiles/BBL` and drops `inherits`. The JSON in this directory is that flattened result:

| `MATERIALIZE_PRINTER` | Machine | Process | Filament |
| --- | --- | --- | --- |
| `x1c` (default) | Bambu Lab X1 Carbon 0.4 nozzle | 0.20mm Standard @BBL X1C | Bambu PLA Basic @BBL X1C |
| `a1` | Bambu Lab A1 0.4 nozzle | 0.20mm Standard @BBL A1 | Bambu PLA Basic @BBL A1 |
| `p1s` | Bambu Lab P1S 0.4 nozzle | 0.20mm Standard @BBL X1C | Bambu PLA Basic @BBL X1C |

The P1S machine file is flattened from the official leaf `Bambu Lab P1S 0.4 nozzle` (`fdm_machine_common` > `fdm_bbl_3dp_001_common` > that leaf). It is a 0.4 mm stainless steel nozzle, `scan_first_layer` 0, and `support_chamber_temp_control` 0. The start gcode is the P1S header. It has no lidar scan (`M972`, `M973`, `M977`) and no chamber heater (`M141`, `M191`).

Orca ships no separate `0.20mm Standard @BBL P1S` process. The P1S machine's `default_print_profile` is `0.20mm Standard @BBL X1C`, and that leaf already lists `Bambu Lab P1S 0.4 nozzle` in `compatible_printers`. The default filament is the same official leaf: `Bambu PLA Basic @BBL X1C`. Those two files are shared with the X1C preset because the P1S machine selects them.

`MATERIALIZE_PROCESS=structural` selects `0.20mm Structural @BBL P1S`. That file is derived here from the flattened standard process: 6 walls, 1.2 mm top and bottom shells, 50% gyroid. The upstream Strength preset is a different profile (6 walls, 25% infill) and is not this file. `MATERIALIZE_FILAMENT=generic-pla` selects `Generic PLA` (density 1.24), flattened from that official leaf. `bambulab-pla-basic` is the default.

`materialize_provenance` on the P1S machine, Generic PLA, and the structural process is a string. It names the OrcaSlicer version and the source preset. Orca ignores unknown string keys. An object value would abort profile loading.

`MATERIALIZE_PROCESS` and `MATERIALIZE_FILAMENT` select a registered variant. A part `print_spec()` can name the same variant. Those environment variables win over the part. `MATERIALIZE_ORCA_MACHINE`, `MATERIALIZE_ORCA_PROCESS`, and `MATERIALIZE_ORCA_FILAMENT` still replace one leaf name and always win. A registered variant stays on the printer key `p1s`.

Each process lists the machine name and `""` in `compatible_printers`. Without the empty entry, Orca 2.4.2 exits with error -17 ("process not compatible") when the settings are loaded from outside the app.

X1C, A1, and P1S have printable area `0x0`, `256x0`, `256x256`, `0x256`. Bambu PLA Basic has filament density 1.26. Generic PLA has density 1.24. The calibration cube in `examples/calibration_cube` sliced with the X1 Carbon preset on Orca 2.4.2 reports 3.96 g and 997 s. The same cube with the A1 preset reports 3.69 g and 1236 s.

`slice_info.config` from a headless run still has an empty `printer_model_id`. The gcode header `printer_model` is filled in, and the slice step records that. Filament weight in `slice_info` is populated once the density is present in the flattened filament file.

Use `--curr-bed-type "Textured PEI Plate"`. The default Cool Plate is the wrong plate for these textured PEI sheets.

Headless Orca still needs host libraries on Linux. Debian 13 (trixie) and Ubuntu 24.04 install them with:

```bash
sudo apt-get install libglu1-mesa libsoup-3.0-0 libwebkit2gtk-4.1-0 libjavascriptcoregtk-4.1-0 libmspack0t64
```

Those packages provide `libGLU.so.1`, `libsoup-3.0.so.0`, `libwebkit2gtk-4.1.so.0`, `libjavascriptcoregtk-4.1.so.0`, and `libmspack.so.0`. Debian 12 and Ubuntu 22.04 provide `libmspack.so.0` in `libmspack0`. The other package names match. For an extracted AppImage, set `ORCA_ROOT` to the directory that contains `bin/orca-slicer` and point `ORCA_SLICER` at `tools/orca-slicer.sh`. The wrapper sets `LD_LIBRARY_PATH` the same way Orca's AppRun does. `materialize preflight` runs `ldd` on that binary before a slice.

Regenerate after an Orca upgrade. The X1C and A1 commands write into `profiles/orca`. A P1S flatten of the official standard process and Bambu PLA Basic would overwrite those shared files with the same settings plus a different `compatible_printers` tail, so write the P1S machine and Generic PLA to a temp directory and copy only those two. Then derive the structural process from the shared standard file:

```bash
python tools/flatten_profiles.py /path/to/resources/profiles/BBL profiles/orca \
  "Bambu Lab X1 Carbon 0.4 nozzle" "0.20mm Standard @BBL X1C" "Bambu PLA Basic @BBL X1C"
python tools/flatten_profiles.py /path/to/resources/profiles/BBL profiles/orca \
  "Bambu Lab A1 0.4 nozzle" "0.20mm Standard @BBL A1" "Bambu PLA Basic @BBL A1"
python tools/flatten_profiles.py /path/to/resources/profiles/BBL /tmp/p1s-prov \
  "Bambu Lab P1S 0.4 nozzle" "0.20mm Standard @BBL X1C" "Generic PLA" --provenance
cp "/tmp/p1s-prov/machine/Bambu Lab P1S 0.4 nozzle.json" profiles/orca/machine/
cp "/tmp/p1s-prov/filament/Generic PLA.json" profiles/orca/filament/
python tools/flatten_profiles.py derive-structural profiles/orca
```

Upstream profile JSON is AGPL-3.0, the same license as OrcaSlicer. Flattening does not change that.
