---
name: materialize
description: Install and run materialize on local storage or your own R2 bucket. Use when building, checking, publishing, snapshotting, or viewing a part, or when a fresh agent has only this repo.
---

# Materialize

People and agents use the same commands. Start on local storage, or use your own bucket. Two storage modes stay apart. Each one can be turned on with its own bucket or local root.

The loop:

1. `build` a parametric part with build123d. The command also runs `check`, and it runs `verify` when the module declares `FUNCTIONS`. A failing check or verify stops the build.
2. `check` the part or assembly against the playbook: watertight mesh, overhangs and ceilings, heat-set boss audit, assembly interference and keep-outs, and plate or manual grouping.
3. `verify` any feature that must move, flex, clamp, or snap. Flexures, snaps, and press fits use beam formulas (no CalculiX). A compliant clamp is meshed with gmsh and solved with CalculiX (`ccx`): fillet, process-zone stress, grip, and fit tolerances. Grip stays unverified until the printed bore and slot are measured.
4. `approve` the design. Approval requires a passing `check` bound to the current module and model hash.
5. `slice` with OrcaSlicer. Slice QA checks hole perimeters in the gcode and mesh overhangs. `preflight` checks the Orca binary first.
6. `approve` the slice. This requires a slice QA pass for that exact gcode hash. After a P1S structural slice with insert bosses, `verify-bosses` checks that those bosses stayed solid in the gcode.
7. `id issue` the sliced job to get its `PART-REV-SLICECHK` ID, when the part sets `PART_REV` (see [docs/part-ids.md](../../docs/part-ids.md)). Re-issue after every slice.
8. `publish` the artifacts.
9. Optionally `print`: upload the sliced job through the gateway, start it, watch status, grab camera frames, and write an outcome.

## Storage modes

1. **Artifact store.** `publish` and `pull` save parts, assemblies, and slices under `parts/<sha>/<part>/`. Bytes are content addressed.
2. **Progress history.** `snapshot` stores every commit (models, `part.py`, provenance, print files, and the manual when that commit has them) plus the history index. Trajectory logs live under `logs/agent/`. `init --hook` is the continual-learning opt-in: the post-commit hook runs `materialize snapshot`. Later runs learn from the whole design, not only the shipped part.

Secrets stay in the environment or a gitignored `.env`. They do not go in `materialize.toml` and they are not command flags. Do not commit `.env`, `data/`, `jobs/`, or slice logs.

Read [docs/playbook.md](../../docs/playbook.md) before changing a part. The short form:

- Each CAD project lives in its own git repo, started with `materialize init`. This materialize checkout is the tool. Do not commit project CAD, parts, jobs, slices, or manuals here. Tool changes (code, presets, playbook, docs) go to materialize through a pull request.
- Print by assembly. A plate groups parts that mate into one assembly. The assembly manual is the source of truth for plate grouping and order, and it has to match the current CAD.
- Build in three stages: make it work, make it work well, then scale.
- Parts are build123d. Do not use Onshape.
- Slice for the machine that will print the part. This repo ships presets for `x1c` (the code default), `a1`, and `p1s`. A part can set `TARGET_PRINTER`.
- Seats, mates, and datums get independent tests. Those tests do not reuse the code that built the feature.
- Each purchased part needs its own named keep-out in the all-pairs interference check. Heat-set bosses are audited on `make_part()`: bore diameter and wall thickness around the full circumference.
- Print checks run by default. Opting out needs `CHECK_OPT_OUT` with a recorded reason. A bridge counts only when it is supported at both ends.
- Hole checks count extruding, nearly closed loops across the hole's layers, in bed coordinates from the arranged 3MF. `approve slice` requires a QA pass for that exact gcode hash.
- Any part that must move, flex, clamp, or snap declares `FUNCTIONS` and passes `materialize verify`. A clamp is meshed from `make_part()` with local CalculiX. Declared tab numbers are a pre-check, not the verdict. Thickness axis Z flexes across layers and fails. An overbuilt split collar can pass stress checks while grip stays unverified until the printed bore and slot gap are measured.
- Nothing is reported ready until an independent reviewer agent says PASS. The designer does not give that pass.
- Run `python -m materialize check <module>` before calling work ready. Fix findings first. Do not merge unless the owner says so.

## Safety

- Do not overwrite an object with different bytes.
- Do not publish a dirty tree without `--allow-dirty`.
- Do not put access keys in `materialize.toml` or on the command line.
- Do not write to a shared bucket, or delete store objects, unless the owner says so. `doctor` writes and then deletes a probe object.
- Verify sha256 on every pull. `pull` exits non-zero when a hash does not match.

## Install

Python 3.11 or newer is required. Python 3.12 with `uv` is recommended. Use `python3` if `python` is missing.

```sh
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

Slicing needs OrcaSlicer 2.4.2 and `ORCA_SLICER`. Rust is needed only for the printer gateway or the fake printer.

## Set up both modes and prove them

Git needs a configured `user.name` and `user.email`. Run this from an empty directory outside the materialize checkout. `my-part` is the project's own git repo (`init --hook` runs `git init`). Add a remote for that repo, for example a new private GitHub repo per project. Do not put the project inside the materialize checkout, and do not commit project CAD to materialize. Commit before publish so the artifact sha and the snapshot sha are the same commit.

```bash
# If Git has no identity yet, substitute your own name and email.
git config --global user.name "Your Name"
git config --global user.email "you@example.com"

python -m materialize init my-part \
  --backend local \
  --root data/artifacts \
  --artifacts-root data/artifacts \
  --history-root data/history \
  --hook \
  --non-interactive
cd my-part
python -m materialize doctor
git add -A
git commit -m "Initial part"
python -m materialize build parts/clip/part.py --out jobs/clip
python -m materialize approve jobs/clip design
python -m materialize publish jobs/clip
python -m materialize snapshot
SHA=$(git rev-parse HEAD)
python -m materialize ls
python -m materialize pull clip --out pulled/clip
python -m materialize pull --snapshot "$SHA" --out pulled/snapshot
```

`$SHA` is `git rev-parse HEAD`. Published bytes land in `data/artifacts`. The snapshot and the history index land in `data/history`. `doctor` must print `"ok": true` before publish.

View the result from the project root:

```sh
python -m materialize view jobs
```

Open the printed URL, usually http://127.0.0.1:8765/browse. Part pages use `#part=...`, assemblies use `#assembly=...`, and objects use `#key=...`. `--assembly-bundle DIR` shows a local assembly bundle and requires a configured store (`MATERIALIZE_STORAGE` or `materialize.toml`).

For R2, use your own bucket and keep the keys in `.env`. Do not point write credentials at a shared bucket unless the owner of that bucket says so.

```bash
python -m materialize config storage \
  --backend r2 \
  --bucket "$R2_BUCKET" \
  --account-id "$R2_ACCOUNT_ID" \
  --artifacts-bucket "$ARTIFACTS_BUCKET" \
  --history-bucket "$HISTORY_BUCKET" \
  --non-interactive
python -m materialize doctor
```

`--no-artifacts` or `--no-history` turns that mode off. Cloud agents still run `snapshot` after each commit, because some checkouts do not run hooks.

## Check and verify

```bash
python -m materialize check parts/clip/part.py
python -m materialize verify parts/clip/part.py
```

`check` and `verify` exit 1 when a finding is an error. `build` writes `verify.json` when the module declares `FUNCTIONS` and fails the build when the feature cannot do its job.

## Where the rest lives

- [docs/storage.md](../../docs/storage.md) for settings, the R2 walkthrough, and the key layout
- [docs/playbook.md](../../docs/playbook.md) for design rules and how to add a learning
- [docs/part-ids.md](../../docs/part-ids.md) for part and slice IDs and the registry
- [docs/annotations.md](../../docs/annotations.md) for notes in the viewer
- [docs/trajectory.md](../../docs/trajectory.md) for agent trajectory logs
- [docs/harnesses/README.md](../../docs/harnesses/README.md) for harness-specific guides
