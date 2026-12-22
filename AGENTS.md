# Agents

People and agents use the same commands. Start on local storage, or use your own bucket. Two storage modes are kept apart.

1. **Artifact store.** `publish` and `pull` save parts, assemblies, and slices under `parts/<sha>/<part>/`. Bytes are content addressed. A key is never replaced with different bytes.
2. **Progress history.** `snapshot` stores every commit (models, `part.py`, provenance, print files, and the manual when that commit has them) plus the history index. Trajectory logs live at `logs/agent/`. Later runs learn from the whole design, not only the shipped part.

Secrets stay in the environment or a gitignored `.env`. They do not go in `materialize.toml` and they are not command flags. Do not commit `.env`, `data/`, `jobs/`, or slice logs. Do not write to a shared bucket unless the owner of that bucket says so. `doctor` writes and then deletes a probe object.

The loop:

1. `build` a parametric part with build123d. The command also runs `check`, and it runs `verify` when the module declares `FUNCTIONS`. A failing check or verify stops the build.
2. `check` the part or assembly against the playbook: watertight mesh, overhangs and ceilings, heat-set boss audit, assembly interference and keep-outs, and plate or manual grouping.
3. `verify` any feature that must move, flex, clamp, or snap. Flexures, snaps, and press fits use beam formulas (no CalculiX). A compliant clamp is meshed with gmsh and solved with CalculiX (`ccx`): fillet, process-zone stress, grip, and fit tolerances. Grip stays unverified until the printed bore and slot are measured.
4. `approve` the design. Approval requires a passing `check` bound to the current module and model hash.
5. `slice` with OrcaSlicer. Slice QA checks hole perimeters in the gcode and mesh overhangs. `preflight` checks the Orca binary first.
6. `approve` the slice. This requires a slice QA pass for that exact gcode hash. After a P1S structural slice with insert bosses, `verify-bosses` checks that those bosses stayed solid in the gcode.
7. `id issue` the sliced job to get its `PART-REV-SLICECHK` ID, when the part sets `PART_REV` (see [docs/part-ids.md](docs/part-ids.md)). Re-issue after every slice.
8. `publish` the artifacts.
9. Optionally `print`: upload the sliced job through the gateway, start it, watch status, grab camera frames, and write an outcome.

Details are in the README's Testing and simulation section and in [docs/playbook.md](docs/playbook.md).

## Install

Python 3.11 or newer is required. Python 3.12 with `uv` is recommended. Use `python3` if `python` is missing.

```sh
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

Slicing needs OrcaSlicer 2.4.2 and `ORCA_SLICER`. Rust is needed only for the printer gateway or the fake printer.

## Checks before review

GitHub Actions is a short lint and unit-test gate (`cargo test`, Clippy, and `pytest -m "not slow"`). A parallel job builds the printer binaries and runs `tests/test_print.py` and `tests/test_probe.py`. The gate skips tests marked `slow` (FEA/CalculiX, gmsh, real Orca slicing, and full example builds) and does not slice on a pull request. Before you ask for review, run `scripts/check-local.sh` on a machine with Python 3.12, `uv`, CalculiX (`ccx`), gmsh, and OrcaSlicer 2.4.2. That script checks `ccx`, a working `import gmsh`, and `ORCA_SLICER` first, builds the printer binaries and runs the Rust tests, then runs the full pytest suite (and fails if the real P1S tests skip) and the example slices.

## Connect and verify

Start outside the tool checkout. Git needs a configured `user.name` and `user.email`.
The hook snapshots each commit, so check the local store before committing.

```bash
# If Git has no identity yet, substitute your own name and email.
git config --global user.name "Your Name"
git config --global user.email "you@example.com"

python -m materialize init my-part --backend local --root data/artifacts --artifacts-root data/artifacts --history-root data/history --hook --non-interactive
cd my-part
python -m materialize doctor
git add -A
git commit -m "Initial part"
```

`init` writes the backend and roots in `materialize.toml`. Keep secrets out of that file. `doctor` must print `"ok": true` before publish or snapshot. S3 and R2 fail the command when the presigned URL is not SigV4.

## Publish, snapshot, pull, and view

Continue in the project repository.

```bash
python -m materialize build parts/clip/part.py --out jobs/clip
python -m materialize check parts/clip/part.py
python -m materialize verify parts/clip/part.py
python -m materialize approve jobs/clip design
python -m materialize publish jobs/clip
python -m materialize snapshot
python -m materialize snapshot --backfill
SHA=$(git rev-parse HEAD)
python -m materialize ls
python -m materialize pull clip --sha "$SHA" --out pulled/clip
python -m materialize pull --snapshot "$SHA" --out pulled/snapshot
python -m materialize view jobs
```

Open the printed URL, usually http://127.0.0.1:8765/browse. `--assembly-bundle DIR` shows a local assembly bundle and requires a configured store. `publish` refuses a dirty worktree unless you pass `--allow-dirty`. `pull` checks every sha256 and exits non-zero on a mismatch. `$SHA` is the full 40-character commit sha from `git rev-parse HEAD`. A snapshot pull needs that full sha; a unique prefix of at least 7 hex characters is only accepted for part pulls. `snapshot` reads git objects, so a dirty worktree does not change the uploaded bytes.

## New project

Every CAD project lives in its own git repo, separate from this materialize checkout. `init --hook` creates that project directory and runs `git init`. Give the repo its own remote, for example a new private GitHub repo. Do not commit project CAD, parts, jobs, slices, or manuals to the materialize repo.

`--hook` is the continual-learning opt-in. It installs a post-commit hook that runs `materialize snapshot`. It does not replace a hook that materialize did not write. Cloud agents still run `snapshot` after each commit, because some checkouts do not run hooks.

## Safety

- Every CAD project lives in its own git repo, started with `materialize init`. This repository is the tool. Do not commit project CAD, parts, jobs, slices, or manuals here. Open a materialize pull request only for tool changes (code, presets, playbook, docs).
- Do not overwrite an object with different bytes.
- Do not publish a dirty tree without `--allow-dirty`.
- Do not put access keys in `materialize.toml` or on the command line.
- Do not write to a shared bucket, or delete store objects, unless the owner says so.
- Verify sha256 on every pull.
- The assembly manual is the source of truth for which parts share a plate and the order they go together. Plates group parts that mate into one assembly. Do not pack a plate just to fill the bed.
- Purchased parts need a named keep-out body in the all-pairs interference test before any pocket is cut around them.
- Heat-set inserts use a `heat_set_insert` boss: hole diameter under the insert outside diameter, depth plus about 1 mm of melt, boss diameter at least 1.5 times the insert outside diameter across, and a center dimple.
- Seats, mates, and datums get their own tests. Those tests do not reuse the code that built the feature.
- A pass from an independent reviewer agent is required before anything is reported ready. Fix findings first.
- Do not merge a pull request unless the owner says so.
- Follow [docs/playbook.md](docs/playbook.md). Run `python -m materialize check <module>` on a part or assembly before calling the work ready.
- Slice for the machine that will print the part. The shipped presets are `x1c` (the code default), `a1`, and `p1s`.

Storage settings, the R2 walkthrough, and the key layout are in [docs/storage.md](docs/storage.md). The design rules and the reason for each one are in [docs/playbook.md](docs/playbook.md). The end-to-end agent commands are in [skills/materialize/SKILL.md](skills/materialize/SKILL.md). This file and the skill are harness-neutral. Harness-specific guides are in [docs/harnesses/README.md](docs/harnesses/README.md), starting with [docs/harnesses/grok-bot.md](docs/harnesses/grok-bot.md).

## Connect a P1S or P1P

Walk the user through the [printer setup checklist](docs/printer-setup.md) before sending a print.

For `materialize-printer raise-bed`, run `--dry-run` first.
For a photo, run `materialize-printer raise-bed --gcode-3mf <plate> --clearance-mm 10 --park --frame-out <jpg>`.
With `--frame-out`, the CLI waits 30 seconds by default (`--settle-secs`), then discards one warm-up frame because the P1S camera serves a stale first frame on a fresh connection.
The CLI waits `--frame-warmup-secs` (default 3 seconds), then saves a fresh frame.
The JSON field `frame.warmup_frames` counts discarded frames (0 if the warm-up grab failed).
Live runs require `--gcode-3mf` of the sliced plate that was printed.
Use `--part-height-mm` to raise the height if the tallest measured material
exceeds the sliced height. Use that flag alone only with `--dry-run`.
Never guess a height. The Z limit is 248 mm.
Never bypass a refusal. Never send raw G28 over a part.

## After starting a print

For any agent that starts a print. Estimate and timer checks use read-only status requests.

1. Right after `materialize-printer start`, get the finish estimate with
   `materialize-printer eta --gcode-3mf <plate.gcode.3mf>`.
   It polls read-only status for up to 3 minutes until the printer reports a
   nonzero remaining time or reaches FINISH or FAILED. If the live value stays
   at 0 while printing, it uses the sliced estimate from the gcode.3mf.
2. Read `check_at` from the JSON. Set a one-time timer or routine in your own
   agent platform for `check_at`. Never sleep or poll in a loop.
3. When the timer fires, run `materialize-printer status`.
   - Still RUNNING, PREPARE or SLICING: set a new one-time timer for the new
     `check_at`. If it is absent, rerun status with the same `--gcode-3mf`
     and plate selection to get a slice fallback.
   - FINISH: take the finish photo with
     `materialize-printer raise-bed --gcode-3mf <plate> --clearance-mm 10 --park --frame-out <jpg>`.
     Log the plate complete. Notify the human to clear the plate, and wait for
     them to say it is cleared before starting the next plate.
   - FAILED: take a photo with `materialize-printer frame --out <jpg>` and notify
     the human with the photo and the HMS list. Do not start the next plate.

`remaining_minutes` is the raw P1S `mc_remaining_time` in minutes.
`remaining_seconds` is `remaining_minutes` times 60 for printer reports.
With a slice fallback, the CLI reports the estimated seconds left for that slice.
Use `--plate N` to select the plate in a multi-plate archive. Without it, the
CLI uses the largest available estimate.
