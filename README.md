# materialize: agent-driven CAD to 3D print pipeline

<p align="center">
  <a href="https://github.com/nathanBurg/materialize/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/nathanBurg/materialize/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg">
  <img alt="Rust" src="https://img.shields.io/badge/rust-printer%20gateway-dea584.svg">
</p>

**materialize is a command-line toolchain that takes a parametric CAD design to a checked, sliced, and printed physical prototype, built to be driven by an AI agent or by hand.**

**For agents:** install the skill into your project with `npx --yes skills add nathanBurg/materialize -y`, or point your agent at [skills/materialize/SKILL.md](skills/materialize/SKILL.md). Most CLI commands print JSON results. Start with the [quick start](#quick-start).

Parts and assemblies are written in [build123d](https://github.com/gumyr/build123d) Python. Every build runs geometric QA against a design playbook, and features that flex, snap, clamp, or press-fit get functional verification, including gmsh + CalculiX FEA for compliant clamps. Approved designs are sliced with OrcaSlicer and checked again in the gcode. Approved jobs go to Bambu Lab printers through a Rust printer client and an authenticated gateway, with status, camera frames, and a recorded outcome. A local 3D viewer shows every published revision, assemblies, and sliced toolpaths layer by layer.

<table>
  <tr>
    <td align="center" width="50%"><img src="docs/images/hero-cam3-rig.png" alt="Raspberry Pi Camera Module 3 on the printed cam3 mount"><br><sub><code>examples/cam3_rig</code>: Camera Module 3 on the printed cam3 mount</sub></td>
    <td align="center" width="50%"><img src="docs/images/cam3-rig-exploded.png" alt="The cam3 rig pulled apart"><br><sub>Same assembly pulled apart for inspection</sub></td>
  </tr>
  <tr>
    <td align="center" width="50%"><img src="docs/images/toolpath-cam3-mount-layer60.png" alt="cam3 mount toolpaths at layer 60 of 105, colored by feature"><br><sub>OrcaSlicer toolpaths of <code>cam3_mount</code> at layer 60 of 105, colored by feature</sub></td>
    <td align="center" width="50%"><img src="docs/images/viewer-assembly-screw-clamp.png" alt="Full screw clamp assembly in the local 3D viewer"><br><sub>The local 3D viewer showing <code>examples/screw_clamp</code> (<code>materialize view</code>)</sub></td>
  </tr>
</table>

<sub>All images come from this repository's own examples, built, sliced (P1S preset), and published with the materialize CLI on local storage.</sub>

[Quick start](#quick-start) · [Pipeline](#pipeline) · [Capabilities](#capabilities) · [Design loop](#design-loop) · [Viewer](#viewer) · [Storage](#storage) · [Printing](docs/printer-setup.md) · [Layout](#layout)

This repository is the tool. Each CAD project lives in its own git repo, started with `materialize init`. Project CAD, parts, jobs, slices, and manuals stay in that project repo. Only changes to the tool itself (code, presets, playbook, docs) land here, through a pull request.

People and their bots should start on local storage, then use their own R2 or S3 bucket if they need a remote store. Do not write to a shared bucket unless the owner of that bucket says so.

## Pipeline

```mermaid
flowchart LR
  prompt[Design intent] --> cad[Parametric CAD<br/>build123d]
  cad --> qa[Geometric QA<br/>check]
  qa --> fea[Functional verify<br/>beam formulas, gmsh + CalculiX]
  fea --> da{approve design}
  da --> slice[Slice<br/>OrcaSlicer]
  slice --> sqa[Slice QA<br/>hole perimeters, overhangs, bosses]
  sqa --> sa{approve slice}
  sa --> pub[Publish<br/>local store or your R2/S3]
  sa --> print[Print<br/>Rust gateway to Bambu Lab]
  print --> cam[Status and camera frames]
  pub --> view[3D viewer<br/>revisions, assemblies, toolpaths]
  cam -. measured outcome .-> cad
  view -. review and annotate .-> cad
```

## Quick start

Three steps to build and view a first part. Python 3.11 or newer is required. OrcaSlicer is only needed for slicing.

On Debian and Ubuntu, install `libglu1-mesa` first with `sudo apt-get install libglu1-mesa`. The gmsh Python wheel needs the system `libGLU.so.1`, and `import gmsh` fails without it.

**1. Install the tool**

```sh
git clone https://github.com/nathanBurg/materialize.git
cd materialize
export MATERIALIZE_HOME="$PWD"
uv python install 3.12
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

Without `uv`, use `python3 -m venv .venv`, activate it as above and run `python -m pip install -e ".[dev]"`. Keep this checkout and use its activated environment in each project. The editable install finds [profiles/orca](profiles/orca/) alongside the source; a regular wheel omits those presets. To point at a separate copy, run `export MATERIALIZE_PROFILES="$MATERIALIZE_HOME/profiles/orca"`. In a new shell, set `MATERIALIZE_HOME` to the tool checkout and run `source "$MATERIALIZE_HOME/.venv/bin/activate"`.

**2. Create a project and build the first part**

Git needs a configured `user.name` and `user.email`. Create a sibling repository for the design. The example part named `clip` starts as a 20 mm cube. The viewer and publisher share `data/artifacts`. The `--hook` option initializes Git and snapshots each commit into `data/history`.

```sh
# If Git has no identity yet, substitute your own name and email.
git config --global user.name "Your Name"
git config --global user.email "you@example.com"

cd "$MATERIALIZE_HOME/.."
python -m materialize init my-part --backend local \
  --root data/artifacts --artifacts-root data/artifacts \
  --history-root data/history --hook --non-interactive
cd my-part
python -m materialize doctor
```

Check for `"ok": true` before the first commit. This local setup needs no cloud credentials. Choose the [preset](#printers) for your machine before building. The example uses a P1S and also works with the fake printer.

```sh
git add -A
git commit -m "Initial part"
export MATERIALIZE_PRINTER=p1s
python -m materialize build parts/clip/part.py --out jobs/clip
python -m materialize approve jobs/clip design
```

### Slice and inspect

**3. Slice, publish, and view**

Continue in `my-part`. For CAD only, skip the first two commands (installing OrcaSlicer is covered below).

```sh
python -m materialize slice jobs/clip
python -m materialize approve jobs/clip slice
python -m materialize publish jobs/clip
python -m materialize view jobs
```

`publish` requires a clean git working tree in the project, including no untracked files, so commit the design first. An untracked file counts as dirty, for example a `check.json` saved in the project root. It stops with `working tree is dirty; commit the design or pass --allow-dirty`.

Open the printed URL (usually [the local viewer](http://127.0.0.1:8765/)). Orbit the model and use [Browse](http://127.0.0.1:8765/browse) to inspect the published revision and sliced toolpaths. The print file is `jobs/clip/job.gcode.3mf`. Stop the viewer with Ctrl+C, then follow the [printer quick start](docs/printer-setup.md) for a fake printer or a P1S.

`init` writes a short project `AGENTS.md`. Give your agent the path to `$MATERIALIZE_HOME/skills/materialize/SKILL.md` for the [full workflow](skills/materialize/SKILL.md), plus this README for slicing, viewing and printing. To install the skill into a project with the skills CLI, run this from the project root:

```sh
npx --yes skills add nathanBurg/materialize -y
```

The skill is copied to `.agents/skills/materialize/SKILL.md`, and a `skills-lock.json` is written. Keep the `-y`, because without it the command stops at an agent selection prompt when no input is available. Its relative links, such as `docs/playbook.md`, point into the materialize checkout. See also the [tool instructions](AGENTS.md) and [harness guides](docs/harnesses/README.md).

The Python CLI can read storage and annotation settings from a gitignored `.env`. Keep secrets out of `materialize.toml` and command flags. Export Orca, viewer bind, printer and gateway settings in the shell.

<details>
<summary><b>Install OrcaSlicer 2.4.2 (Linux and macOS)</b></summary>

Choose your platform on the [OrcaSlicer 2.4.2 release page](https://github.com/SoftFever/OrcaSlicer/releases/tag/v2.4.2). You can skip this step to build and view CAD only.

**Linux** (Debian 13 or Ubuntu 24.04, x86-64). Extract the same AppImage as the [worker image](Dockerfile). The wrapper sets its library path.

```sh
sudo apt-get install libglu1-mesa libsoup-3.0-0 libwebkit2gtk-4.1-0 libjavascriptcoregtk-4.1-0 libmspack0t64
mkdir -p "$HOME/orca"
(
  set -e
  cd "$HOME/orca"
  curl -fL https://github.com/SoftFever/OrcaSlicer/releases/download/v2.4.2/OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.4.2.AppImage -o orca.AppImage
  chmod +x orca.AppImage
  ./orca.AppImage --appimage-extract
)
export ORCA_ROOT="$HOME/orca/squashfs-root"
export ORCA_SLICER="$MATERIALIZE_HOME/tools/orca-slicer.sh"
python -m materialize preflight
```

Debian 12 and Ubuntu 22.04 call the last package `libmspack0`.

**macOS**. Download the Mac disk image for your processor and drag OrcaSlicer to Applications. The usual executable is `/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer`. Read the bundle's executable name to use the installed path. Skip the Linux-only ELF and `ldd` check when slicing on macOS.

```sh
app=/Applications/OrcaSlicer.app
export ORCA_SLICER="$app/Contents/MacOS/$(plutil -extract CFBundleExecutable raw "$app/Contents/Info.plist")"
test -x "$ORCA_SLICER"
export MATERIALIZE_SKIP_ORCA_PREFLIGHT=1
```

</details>

<details>
<summary><b>CAD dependencies: build123d, gmsh, and CalculiX</b></summary>

The editable install includes build123d, gmsh and pytest. Only compliant clamp solves need CalculiX (`ccx`). On Debian and Ubuntu install `sudo apt-get install calculix-ccx libglu1-mesa`. The gmsh Python wheel needs the system `libGLU.so.1` even without OrcaSlicer.

On macOS, run `brew search calculix`. If Homebrew lists a solver formula named `calculix`, use `brew install calculix`. For a third-party tap, use the full formula name shown by the search. If no formula is available, install a macOS build of CalculiX and put `ccx` on PATH. Check both dependencies before running a clamp solve.

```sh
command -v ccx
python -c "import gmsh"
```

</details>

<details>
<summary><b>Printer presets and connection security</b></summary>

### Printers

`MATERIALIZE_PRINTER` selects the flattened machine, process, and filament together. The code default is `x1c`. The shipped presets are `x1c`, `a1`, and `p1s`. Slice for the machine that will print the part. A part can set `TARGET_PRINTER`; `slice` fails when that value and the active profile differ.

`MATERIALIZE_PROCESS` and `MATERIALIZE_FILAMENT` select a registered variant (`standard`, and on P1S also `structural`, `bambulab-pla-basic`, `generic-pla`). A part can name the same variant in `print_spec()`. Those two variables win over the part. `MATERIALIZE_ORCA_MACHINE`, `MATERIALIZE_ORCA_PROCESS`, and `MATERIALIZE_ORCA_FILAMENT` override one profile name at a time and always win. See [profiles/orca/README.md](profiles/orca/README.md).

`PRINTER_MODEL` is the gateway protocol (`a1`, `a1mini`, `p1`, or `x1`), not the slicer preset. A sliced P1S job goes to the gateway with `PRINTER_MODEL=p1`.

To send prints on current Bambu P1S/P1P firmware, enable **LAN Only Mode** and then **Developer Mode** in the printer's **Settings > WLAN** menu. Set `MATERIALIZE_PRINTER_DEBUG=1` for connection diagnostics. The access code is redacted. See the [P1S/P1P setup checklist](docs/printer-setup.md).

MQTT, implicit FTPS, and the port 6000 JPEG camera require the printer certificate's common name to exactly match `PRINTER_SERIAL` and verify the TLS handshake signature. By default, the printer may present a self-signed chain. Anyone who can impersonate the printer on the network can generate a certificate with the same serial.

Set `PRINTER_CA_FILE` to a PEM file containing the trusted printer CA certificate to also require a valid chain to that CA. CA validation requires an X.509 v3 leaf certificate. The serial check still applies when connecting by LAN IP. These settings apply to the printer CLI and gateway. The X1 camera is disabled by default. Setting `MATERIALIZE_ALLOW_INSECURE_X1_CAMERA=1` opts into ffmpeg over RTSPS without certificate verification and exposes the access code in process arguments. The probe never enables this path.

</details>

## Capabilities

| | What materialize does |
| --- | --- |
| **Design and CAD** | Parametric parts and assemblies in build123d, rebuilt from `part.py` with `--set` parameters. Build output is STEP, STL, 3MF, GLB, and a preview. Existing OpenSCAD meshes are accepted. Machining export writes STEP (AP214/AP242) or 1:1 DXF shop bundles with a process manifest. |
| **Automated QA and FEA** | `check` runs the playbook: watertight mesh and a single print shell, overhangs, unsupported starts, internal ceilings, heat-set boss bore and wall audit, all-pairs assembly interference with named keep-outs, and plate or manual grouping. `verify` checks flexures, snaps, and press fits with beam formulas, and solves compliant clamps with gmsh and CalculiX C3D10. Approvals are bound to the module, model, and gcode hashes. |
| **Slicing and printing** | OrcaSlicer 2.4.2 with flattened presets for the Bambu Lab X1 Carbon, A1, and P1S. Slice QA checks hole, recess, and pocket perimeters in the gcode and rechecks overhangs. `verify-bosses` confirms insert bosses stayed solid. The Rust printer client and gateway upload, start, pause, stop, and watch jobs, capture camera frames, and record outcomes. A fake printer is included for testing without hardware. |
| **3D viewer and iteration** | `materialize view` serves a local three.js viewer for parts, assemblies (including exploded views), and revisions in the store. Browse shows sliced toolpaths layer by layer. Annotations drawn in the viewer or added on the CLI feed the next revision. Commit snapshots and trajectory logs keep earlier designs available to later runs. |
| **Works with any agent harness** | Everything is a CLI command with JSON output, so any coding agent can drive it. [AGENTS.md](AGENTS.md) and [skills/materialize/SKILL.md](skills/materialize/SKILL.md) are the general instructions for any harness, including Hermes, OpenClaw, and pi. Harness-specific guides live in [docs/harnesses/](docs/harnesses/README.md). |

<table>
  <tr>
    <td align="center" width="25%"><img src="docs/images/cam3-mount.png" alt="cam3 mount"><br><sub><a href="examples/cam3_mount/">cam3_mount</a><br>Pi Camera Module 3 mount, tilted 30 degrees</sub></td>
    <td align="center" width="25%"><img src="docs/images/slide-clip.png" alt="slide clip"><br><sub><a href="examples/slide_clip/">slide_clip</a><br>Clip for a 75 x 25 mm glass slide</sub></td>
    <td align="center" width="25%"><img src="docs/images/heatset-boss.png" alt="heat-set boss block"><br><sub><a href="examples/heatset_boss/">heatset_boss</a><br>Block with an M3 heat-set insert boss</sub></td>
    <td align="center" width="25%"><img src="docs/images/optics-mount.png" alt="optics mount"><br><sub><a href="examples/optics_mount/">optics_mount</a><br>6 mm 6061 milled mount, STEP export</sub></td>
  </tr>
</table>

## Design loop

1. `build` a parametric part with build123d. The command also runs `check`, and it runs `verify` when the module declares `FUNCTIONS`. A failing check or verify stops the build.
2. `check` the part or assembly against the playbook: watertight mesh, overhangs and ceilings, heat-set boss audit, assembly interference and keep-outs, and plate or manual grouping.
3. `verify` any feature that must move, flex, clamp, or snap. Flexures, snaps, and press fits use beam formulas (no CalculiX). A compliant clamp is meshed with gmsh and solved with CalculiX (`ccx`): fillet, process-zone stress, grip, and fit tolerances. Grip stays unverified until the printed bore and slot are measured.
4. `approve` the design. Approval requires a passing `check` bound to the current module and model hash.
5. `slice` with OrcaSlicer. Slice QA checks hole perimeters in the gcode and mesh overhangs. `preflight` checks the Orca binary first.
6. `approve` the slice. This requires a slice QA pass for that exact gcode hash. After a P1S structural slice with insert bosses, `verify-bosses` checks that those bosses stayed solid in the gcode.
7. Run `id issue <job>` after each slice for parts that set `PART_REV`. See [part IDs](docs/part-ids.md).
8. `publish` the artifacts.
9. Optionally `print`: upload the sliced job through the gateway, start it, watch status, grab camera frames, and write an outcome.

Agents must run `materialize prints left --json` before reporting anything about remaining prints. See the [local print tracker](docs/print-tracker.md) for plate updates, holds, and reprints.

Remote agents talk only to the gateway. The printer access code stays in the gateway environment.

## Iteration loop

In your project, edit `parts/clip/part.py` and commit the change. Run `python -m materialize build parts/clip/part.py --out jobs/clip` again, approve the new design and repeat [Slice and inspect](#slice-and-inspect). Each rebuild needs fresh approvals. `publish` refuses a dirty tree unless you pass `--allow-dirty`. It refuses to replace a key with different bytes.

For a separate tool demo, change the shipped stage clip from 18 to 22 mm. Run these commands from the tool checkout. Leave project storage and publishing in the project repo.

```sh
cd "$MATERIALIZE_HOME"
python -m materialize build examples/stage_clip/part.py --out jobs/stage_clip --set length=22
python -m materialize approve jobs/stage_clip design
python -m materialize slice jobs/stage_clip
python -m materialize approve jobs/stage_clip slice
```

Details of `check`, `verify`, slice QA, and `verify-bosses` are in [Testing and simulation](#testing-and-simulation) and [docs/playbook.md](docs/playbook.md).

The P1S structural example, including insert bosses, is `examples/heatset_boss` (not `examples/heat_set_boss`, which is the catalog boss used by the auditor):

```sh
export MATERIALIZE_PRINTER=p1s
python -m materialize build examples/heatset_boss/part.py --out jobs/heatset_boss
python -m materialize approve jobs/heatset_boss design
python -m materialize slice jobs/heatset_boss
python -m materialize verify-bosses jobs/heatset_boss
```

## Testing and simulation

Before subassembly review, update the [assembly manual](docs/assembly.md) and check insertion paths and tool access against the current CAD.

`build` already runs these gates and fails if they report an error. Run the commands yourself to see the report. `check` and `verify` need no CalculiX on a part that does not declare `FUNCTIONS`. A clamp solve needs `ccx` and the gmsh Python module on PATH.

- `python -m materialize check <module>` runs the playbook checks and exits 1 when a finding is an error: watertight mesh and a single print shell, overhangs, unsupported starts, and internal ceilings, heat-set boss bore and wall audit plus undeclared catalog cavities, all-pairs assembly interference (purchased parts need named keep-outs), and plate or manual grouping. Print-mesh checks run by default; skip them only with `CHECK_OPT_OUT` and a recorded reason. `check` also reports `verify` failures when `FUNCTIONS` are declared.
- `python -m materialize verify <module>` runs the functional checks declared as `FUNCTIONS` or `functions()`. Flexures, snaps, and press fits use local beam formulas. A `compliant_clamp` is meshed from `make_part()` with gmsh and solved with CalculiX C3D10 (`ccx` on PATH). The verdict uses fillet stress, process-zone stress, support reaction, and grip at the declared fit tolerances. Declared tab numbers are a pre-check, not the verdict. Thickness axis Z (bending across layers) fails. Grip stays unverified, and the result is not a pass, until `measured_bore_diameter_mm` and `measured_slot_gap_mm` are both set. Writes `verify.json` when you pass `--out`.
- `slice` runs print QA on the gcode: hole, recess, and pocket perimeters must appear as extruding loops on each layer of the feature, and the mesh is checked for overhangs again. `approve <job> slice` requires that QA pass for the exact gcode hash.
- `python -m materialize verify-bosses <job>` checks that declared heat-set bosses stayed solid in the sliced gcode (solid infill or perimeters, no sparse infill).
- `python -m materialize id issue <job>` gives a sliced job its `PART-REV-SLICECHK` ID and records it in the registry. A part that declares `PART_ID` is validated by `check` and by slice QA. See [docs/part-ids.md](docs/part-ids.md).
- `manufacture` also runs shop-export checks (thin walls, sharp corners, slots, and tap callouts) when it writes a STEP or DXF bundle. That is not part of the print loop. See [docs/manufacture.md](docs/manufacture.md).

The design rules and the reason for each gate are in [docs/playbook.md](docs/playbook.md). General agent instructions are in [AGENTS.md](AGENTS.md). Harness-specific guides are in [docs/harnesses/README.md](docs/harnesses/README.md), starting with [docs/harnesses/grok-bot.md](docs/harnesses/grok-bot.md).

## Viewer

`view` serves a page for one part, a whole assembly, or the configured store. Drag to orbit, scroll to zoom, right-drag to pan. The page binds to `127.0.0.1:8765` unless you pass `--host` and `--port`. With no arguments, `view` uses `./jobs` when that directory exists, and the store from `MATERIALIZE_STORAGE` when that is set. Local job directories work with no bucket configured.

```sh
python -m materialize view jobs
MATERIALIZE_STORAGE=local python -m materialize view
MATERIALIZE_STORAGE=r2 python -m materialize view
```

Open the printed `/browse` URL. The home page groups revisions and links to CAD parts, assemblies, and sliced toolpaths. Browse reads the bucket through the viewer server, so it needs no bucket CORS rule. Presigned GET URLs are used only when you are not on Browse and you did not pass `--proxy`. Those URLs need a CORS rule for the viewer origin; `--proxy` streams the objects instead.

### Assembly example: screw clamp

[`examples/screw_clamp/`](examples/screw_clamp/) is a small multi-part assembly: three printed parts (threaded anchor plate, drive handle, and press puck) plus a Tr8x2 lead screw, a brass flange nut, four M3 screws, a 608 bearing, and a cutaway housing. Build each part on its own, then build the assembly and open it in the viewer.

```sh
python -m materialize build examples/screw_clamp/anchor.py --out jobs/screw_clamp_anchor
python -m materialize build examples/screw_clamp/assembly.py --out jobs/screw_clamp
python -m materialize view jobs/screw_clamp
```

<table>
  <tr>
    <td align="center" width="50%"><img src="docs/images/screw-clamp-parts.png" alt="The three printed parts of the screw clamp: anchor, handle, and puck"><br><sub>The three printed parts, each built from its own module</sub></td>
    <td align="center" width="50%"><img src="docs/images/viewer-assembly-screw-clamp.png" alt="The full screw clamp assembly open in the local 3D viewer"><br><sub>The full assembly in `materialize view`, with the assembly tree and Explode slider</sub></td>
  </tr>
</table>

Published assemblies may have `view.json`, `placement.json`, or both. The viewer can show a placement-only assembly. If a `placement.json` has no usable positions, it can fall back to an expanded plan under `plans/` in the store, or to a local file passed with `--placement FILE`. Parts without recorded placement appear in a staging row.

<details>
<summary><b>Assembly bundles, revision refs, and non-loopback binds</b></summary>

To view a full assembly before it is published, pass a local bundle with `materialize view --assembly-bundle DIR` (repeatable). This flag requires a configured store (`MATERIALIZE_STORAGE` or `materialize.toml`). `DIR/view.json` carries `git_sha` and `parts` (`id`, `mesh`, `transform` as a glTF Y-up matrix, optional `kind` of `printed` or `placeholder`, `color`, and `part` for the matching part folder). The viewer shows that bundle as the placement for any commit whose sha matches, draws placeholders as grey stand-ins with a legend, and writes nothing to the store. A `view.json` that lists parts is authoritative: only those parts appear.

A short ref that starts more than one revision, including a 7-character legacy folder, is reported ambiguous; use a longer sha. Part links look like [http://127.0.0.1:8765/browse#part=stage_clip](http://127.0.0.1:8765/browse#part=stage_clip). Assembly and object links use `#assembly=...` and `#key=...`.

A bind that is not loopback requires `MATERIALIZE_VIEW_TOKEN`. Open `http://<host>:<port>/?token=...` once. The server sets an HttpOnly cookie and redirects so the token leaves the address bar.

</details>

In CAD or Assembly, choose **Annotate**, draw a loop, and write a note. The same workflow is on the CLI. See [docs/annotations.md](docs/annotations.md). Annotation posts are the viewer's only writes.

## Storage

Use local mode, or your own private S3-compatible bucket. Do not point write credentials at a shared bucket unless the owner of that bucket says so. `doctor` writes and then deletes a probe object, so it needs write access on the bucket you configure. `publish`, `snapshot`, and annotations also write. Never overwrite an object with different bytes, and never delete store objects unless the owner says so.

```sh
python -m materialize config storage \
  --backend r2 \
  --bucket "$R2_BUCKET" \
  --account-id "$R2_ACCOUNT_ID" \
  --non-interactive
python -m materialize doctor
```

Put `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` in `.env`. For read-only browsing, use an Object Read only token. For publish, snapshot, `doctor`, or annotations, the token must be allowed to write.

Default keys look like this. Writers still record the history index at `cad/history/<repo>/index.json` by default. The viewer also reads `history/<repo>/index.json`, including a `by_sha` map, and `history/<repo>/snapshots/<sha40>/`.

```text
parts/<git-sha>/<part>/{model.step,model.stl,model.3mf,model.glb,view.json,meta.json}
parts/<git-sha>/<part>/<printer>/slices/<gcode-sha256[:12]>/{job.gcode.3mf,preview.png,meta.json}
parts/<git-sha>/<assembly>/{view.json,placement.json}
runs/<run-id>/{status.jsonl,frames/,outcome.json}
logs/agent/<session_id>.jsonl
history/<repo>/snapshots/<sha40>/
cad/history/<repo>/index.json
```

Settings, the R2 walkthrough, guarantees, and `store backup` / `store verify` are in [docs/storage.md](docs/storage.md).

## Machining, print gateway, and tests

`python -m materialize manufacture examples/frame_plate/part.py --out jobs/frame_plate` writes a shop bundle. Nothing here places an order. See [docs/manufacture.md](docs/manufacture.md).

The gateway defaults to `127.0.0.1:8080` and requires a bearer token (`MATERIALIZE_GATEWAY_TOKEN`). For remote access, explicitly set `MATERIALIZE_GATEWAY_BIND` to the intended address and port and protect the HTTP connection with a TLS reverse proxy or encrypted tunnel. Block direct access to the plaintext listener.

Follow the [printer quick start](docs/printer-setup.md) to build the binaries, export settings and run an approved job against a real or fake printer. Optional diagnostics and certificate settings are under [Printers](#printers).

<details>
<summary><b>Finished-part photos on a P1S, and print ETA</b></summary>

### Finished-part photos on a P1S

Preview the move with `materialize-printer raise-bed --gcode-3mf job.gcode.3mf --clearance-mm 10 --park --dry-run`. The optional `--park` moves the toolhead to the back-right at X250 Y250. Both coordinates can be overridden within 0 to 256 mm. X and Y must be homed. Z moves to the clearance target before the toolhead moves in XY. Live runs require the sliced 3MF of the plate that was printed. Use `--plate N` to select one plate. By default, the CLI uses the tallest height across all plates in the archive. Set `PRINTER_MODEL=p1` and replace `--dry-run` with `--frame-out finished.jpg` to capture a JPEG. Use `--part-height-mm` to increase the height if measured material is taller than the slice. The height flag can be used by itself only with `--dry-run`. The Z limit is 248 mm. Use the actual slice or a measurement for the preview and never guess the height. See the [finished-part photo instructions](docs/printer-setup.md#photograph-a-finished-p1s-print).

Use `materialize-printer eta --gcode-3mf <plate.gcode.3mf>` for a read-only finish estimate after starting a print. The `eta` and `status` commands accept `--plate N` and use the largest available slice estimate when no plate is selected. Status JSON includes `estimate_source` and `next_step`, plus `estimated_finish_at` and `check_at` when available. `remaining_minutes` reports the raw printer value, and `remaining_seconds` converts printer minutes to seconds. When the slice supplies the estimate, the CLI reports its estimated seconds left.

</details>

### Tests

GitHub Actions is a short gate: `cargo test`, Clippy, and `pytest -m "not slow"`. A parallel job builds the printer and gateway binaries and runs `tests/test_print.py` and `tests/test_probe.py`. The workflow runs on pull requests and on pushes to `main`, with a 10 minute job timeout, and should finish in under five minutes. It does not install CalculiX and it does not slice. Tests marked `slow` cover FEA/CalculiX, gmsh, real Orca slicing, and full example builds. `scripts/check-local.sh` also runs the print and probe tests, after it builds those binaries.

Before you ask for review, run the full suite on a machine with Python 3.12, `uv`, CalculiX (`ccx`), gmsh, and OrcaSlicer 2.4.2:

```sh
scripts/check-local.sh
```

That script uses `uv` and Python 3.12, runs pytest including slow tests, runs `cargo test` and Clippy when `cargo` is available, and slices the example parts. A manual `workflow_dispatch` of the `ci` workflow can still build the worker image and slice on GitHub.

A fast local pass is `python -m pytest -m "not slow"`. The full pytest suite is `python -m pytest`.

## Layout

<details>
<summary><b>Repository layout</b></summary>

| Path | Role |
| --- | --- |
| `materialize/` | Python CLI: build, check, verify, approve, slice, preflight, publish, id, print, manufacture, view |
| `materialize/manufacture/` | STEP and DXF bundles for a shop |
| `materialize/viewer/` | Static 3D page. three.js r170 is vendored |
| `AGENTS.md` | Agent rules and the connect, publish, snapshot, pull, and view commands |
| `skills/materialize/SKILL.md` | End-to-end agent skill |
| `docs/storage.md` | Storage backends, R2 setup, publish, pull, snapshots, and verified backup |
| `docs/playbook.md` | Design rules, plate grouping, manuals, mesh QA, functional verify, and how to add a learning |
| `docs/harnesses/` | Harness-specific agent guides. Start at [docs/harnesses/README.md](docs/harnesses/README.md); Grok Bot is [docs/harnesses/grok-bot.md](docs/harnesses/grok-bot.md) |
| `docs/annotations.md` | Annotation format, CLI, and worker recipes |
| `docs/trajectory.md` | Agent trajectory logs: schema, env vars, upload |
| `docs/assembly.md` | Assembly manual required before a subassembly review |
| `docs/part-ids.md` | Part and slice IDs (`PART-REV-SLICECHK`), the registry, and the QA gate |
| `docs/manufacture.md` | How to declare a process spec; Phase 2 and 3 |
| `docs/evidence/` | Generated bundles for the two machining examples |
| `examples/stage_clip/` | Original parametric clip used to exercise the loop |
| `examples/calibration_cube/` | 20 mm cube with embossed axis labels |
| `examples/marking_coupon/` | Text-only P1S PLA coupon with embossed and debossed serials for OCR. Slice with `MATERIALIZE_PRINTER=p1s`. |
| `examples/cam3_mount/` | Raspberry Pi Camera Module 3 mount, tilted 30 degrees |
| `examples/cam3_rig/` | Camera Module 3 on the cam3 mount, for the 3D viewer |
| `examples/screw_clamp/` | Screw clamp (Tr8x2 bearing press): three printed parts and `assembly.py`, which adds the lead screw, flange nut, M3 screws, bearing, and a cutaway housing for the 3D viewer |
| `examples/slide_clip/` | Original clip for a 75 x 25 mm glass slide |
| `examples/heat_set_boss/` | Catalog M3 heat-set boss from the shared insert spec, used by the boss auditor |
| `examples/heatset_boss/` | 24 x 16 x 8 mm block with that boss and a structural `print_spec()`, used by the P1S slice checks |
| `examples/frame_plate/` | 3 mm 6061 frame plate, exported as DXF |
| `examples/optics_mount/` | 6 mm 6061 milled mount with a pocket and a declared M3 tap |
| `profiles/orca/` | Flattened Orca 2.4.2 profiles for the X1 Carbon, the A1, and the P1S |
| `tools/flatten_profiles.py` | Rebuild those profiles from an Orca `resources/profiles/BBL` tree |
| `tools/apt-packages.txt` | Host packages for the worker image, including Orca's shared libraries |
| `tools/orca-slicer.sh` | `ORCA_SLICER` wrapper for an extracted AppImage |
| `crates/printer` | Rust printer client and fake printer |
| `crates/printer-cli` | `materialize-printer` JSON CLI, including `fake` |
| `crates/gateway` | Authenticated HTTP API in front of the client |
| `tools/probe.py` | Read-only status and optional JPEGs via `materialize-printer` on PATH using its `PRINTER_*` environment |
| `deploy/` | systemd unit and aarch64 deploy script |

</details>

## License

Copyright 2026 Nathan Burg. Original code is licensed under [Apache-2.0](LICENSE).

The [Orca presets](profiles/orca/CHANGES.md) derive from OrcaSlicer 2.4.2 and remain [AGPL-3.0-only](profiles/orca/LICENSE).

materialize uses gmsh (GPL-2.0-or-later) in process. Anyone distributing materialize together with gmsh must do so under GPL-3.0 terms.

OrcaSlicer, CalculiX and OpenSCAD are separate programs under their own licenses. See also [third-party notices](THIRD_PARTY_NOTICES.md).
