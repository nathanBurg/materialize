# Storage

Materialize keeps two kinds of records. A project can turn each one on separately and give it its own bucket or local root. When those tables are omitted, both modes share the `[storage]` backend.

1. **Artifact store.** `publish` and `pull` save the objects people print and share: parts, assemblies, and slice versions. Keys are content addressed and are never replaced with different bytes. Config: `[storage.artifacts]`.
2. **Progress history.** Each snapshot records the committed tree's file hashes and stores selected files. Agent trajectories are stored separately. `ls` lists snapshots and `pull --snapshot` restores the uploaded files. `init --hook` opts in to recording commits automatically. Config: `[storage.history]`.

Secrets never go in `materialize.toml`. Put them in the environment or a gitignored `.env`.

## Choose a backend

```bash
python -m materialize config storage \
  --backend r2 \
  --bucket "$R2_BUCKET" \
  --account-id "$R2_ACCOUNT_ID" \
  --non-interactive

python -m materialize doctor
```

`--backend` is `local`, `s3`, or `r2`. The R2 preset writes the endpoint `https://<account-id>.r2.cloudflarestorage.com` and sets the region to `auto`. Pass `--endpoint` to use a different host. Omit `--non-interactive` on a terminal and the command asks for the missing values.

`doctor` checks credentials, bucket reachability, and one probe object (list, put, get, delete). For S3 and R2 it also checks that a create-only write is honoured (`conditional_put`, `If-None-Match`) and that a presigned GET is SigV4 (`X-Amz-Algorithm=AWS4-HMAC-SHA256`). It prints one JSON object and does not print secret values. Userinfo in an endpoint (`user:password@host`) is redacted in that JSON. A failed check exits non-zero.

Local storage needs no credentials. These two roots keep saved parts apart from commit history:

```bash
python -m materialize config storage \
  --backend local \
  --root data/store \
  --artifacts-root data/artifacts \
  --history-root data/history \
  --non-interactive
```

`--no-artifacts` or `--no-history` turns that mode off. `--artifacts-bucket` and `--history-bucket` point a mode at its own bucket. A mode with no table of its own uses the shared `[storage]` backend.

## Settings

Process environment wins over `.env`. Both win over `materialize.toml`. For the shared bucket, endpoint, and region, every `S3_*` and `R2_*` name is read in that order inside each layer: a set `R2_BUCKET`, `R2_ENDPOINT_URL`, or `R2_REGION` overrides that shared file value when the matching `S3_*` name is unset. The same layering applies to access keys. `R2_BUCKET` does not replace `[storage.artifacts].bucket` or `[storage.history].bucket`. A mode uses its own bucket when that table sets one, and otherwise inherits the shared bucket.

The endpoint itself has one more step, and only for an `r2` backend. `S3_ENDPOINT_URL` in the process environment wins, then `R2_ENDPOINT_URL`, then those names in `.env`, then `storage.endpoint` in the toml. `R2_ACCOUNT_ID` builds `https://<account-id>.r2.cloudflarestorage.com` only when no endpoint was set. It does not replace an endpoint from the environment or the file.

| Setting | File | Environment |
| --- | --- | --- |
| Backend | `storage.backend` | `MATERIALIZE_STORAGE` (`local`, `s3`, or `r2`) |
| Bucket | `storage.bucket` | `S3_BUCKET`, then `R2_BUCKET` if `S3_BUCKET` is unset |
| Endpoint | `storage.endpoint` | `S3_ENDPOINT_URL`, then `R2_ENDPOINT_URL` if `S3_ENDPOINT_URL` is unset |
| Account id | `storage.account_id` | `R2_ACCOUNT_ID` |
| Region | `storage.region` | `S3_REGION`, then `R2_REGION` if `S3_REGION` is unset |
| Local root | `storage.root` | `MATERIALIZE_STORAGE_ROOT` |
| Parts prefix | `storage.prefixes.parts` | `MATERIALIZE_PARTS_PREFIX` (default `parts`) |
| Runs prefix | `storage.prefixes.runs` | `MATERIALIZE_RUNS_PREFIX` (default `runs`) |
| Snapshot prefix | `storage.prefixes.snapshots` | `MATERIALIZE_SNAPSHOTS_PREFIX` (`snapshots` is the legacy read prefix) |
| History prefix | `storage.prefixes.history` | `MATERIALIZE_HISTORY_PREFIX` (default `cad/history`) |
| Log prefix | `storage.prefixes.logs` | `MATERIALIZE_LOGS_PREFIX` (default `logs/agent`) |

Credential environment variables, never written to the config file:

| Variable | Role |
| --- | --- |
| `S3_ACCESS_KEY_ID` | S3 access key. Used when set, including for an R2 backend. |
| `S3_SECRET_ACCESS_KEY` | S3 secret key. Used when set, including for an R2 backend. |
| `R2_ACCESS_KEY_ID` | R2 access key. Used only when `S3_ACCESS_KEY_ID` is unset. |
| `R2_SECRET_ACCESS_KEY` | R2 secret key. Used only when `S3_SECRET_ACCESS_KEY` is unset. |

`config storage` writes `.env.example` next to the toml when that file is missing. Copy it to `.env` and fill it in. `.env` is gitignored.

A custom endpoint uses path-style addressing and SigV4, so MinIO and R2 both work. R2 rejects SigV2.

## R2 walkthrough

1. Create your own private bucket. Leave it private. Do not use a shared bucket unless the owner of that bucket says so.
2. Create an API token that can read and write objects in that bucket. You do not need account-wide admin.
3. Copy the account id from the R2 overview. It is not a secret. The access key id and the secret are.
4. Write the project file:

```bash
python -m materialize config storage \
  --backend r2 \
  --bucket "$R2_BUCKET" \
  --account-id "$R2_ACCOUNT_ID" \
  --non-interactive
```

5. Put the token in `.env`:

```bash
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
```

6. Run `python -m materialize doctor`. `ok` is true only when the probe object was written, read back, presigned with SigV4, and deleted. `doctor` needs write access. Use this on your own bucket, not on a shared bucket, unless the owner of that bucket says so.

Browse reads objects through the viewer server, so it needs no bucket CORS rule. Presigned SigV4 GET URLs are used only when you are not on Browse and you did not pass `--proxy`. Those URLs need a CORS rule for the viewer origin. The bucket stays private.

## Key layout

Prefixes below are the defaults. A project can rename them in `[storage.prefixes]` or with `--parts-prefix` and the other prefix flags. `publish`, print run uploads, trajectory logs, `ls`, and `pull` all read those same prefixes, so a custom parts prefix is where `ls` and `pull` look.

```text
parts/<sha40>/<part>/{model.step,model.stl,model.3mf,model.glb,view.json,meta.json}
parts/<sha40>/<part>/<printer>/slices/<gcode-sha12>/{job.gcode.3mf,preview.png,meta.json}
parts/<sha40>/<assembly>/{view.json,placement.json}
runs/<run-id>/...    logs/agent/<session-id>.jsonl
ids/{parts/<code>,names/<part>,issued/<id>}.json    (part ID registry, not renamable)
history/<repo>/snapshots/<sha40>/{manifest.json,files.json,manifest.sha256,commit_meta.json}
cad/history/<repo>/{index.json,index.json.sha256,refs.json,commits/<sha40>/<track>.json}
```

`publish` writes part and assembly artifacts, including P1S slices when a job records that printer and contains `job.gcode.3mf`. New part metadata records the slice it was published with. Later slices get their own versioned metadata. Assembly `placement.json` carries the member transforms from `view.json` in glTF's Y-up millimeters. Supply the plan on first publish with `--plan plan/path.json` or a `plan_path` on the job or view. The placement record includes the required plan path and hashes. Print runs and agent trajectory uploads write their own prefixes. The part ID registry lives under `ids/` in the artifact store, one create-only object per record. See [part-ids.md](part-ids.md). Local artifact writes use hardlinks under `blobs/`. S3 writes directly to the logical key.

`snapshot` reads committed git data and uploads files under `projects/`, `plan/`, `parts/` and `assemblies/` by default. Repeat `--include <path-prefix>` to select different files, or use `--include .` to upload the full tree. The snapshot hook's JSON config accepts the same list as `"include"`, with an empty list using the defaults. Each manifest records every tracked file's path, size, and SHA-256. Excluded records carry `"uploaded": false` and appear in `pull --snapshot` output under `not_uploaded`. The hashes identify excluded files if their bytes are available elsewhere. Existing manifests retain their recorded selection. Use a distinct prefix and track to store a different selection for the same commit.

Before writing, `snapshot` prints the resolved local directory or bucket to stderr. Disabled history blocks all destinations, including explicit exports. With `--if-enabled`, the hook skips disabled history silently.

For remote snapshots, configure an S3 or R2 backend in `materialize.toml`, pass `--backend r2`, or select a saved remote hook with `--config`. Environment variables alone never enable uploads, even with `MATERIALIZE_STORAGE=r2` and all `R2_*` values set. Without a backend or export directory, `snapshot` exits before creating a client. A configured history bucket takes precedence over `R2_BUCKET`.

`--export-dir` selects local storage even with a saved remote hook. Combining it with `--backend r2` is an error. To override local history for one upload, pass `--backend r2` explicitly. A saved remote hook setting cannot override local history on its own.

`--map TRACK=PREFIX` and explicit snapshot prefixes still select the write location. Local `--export-dir` places the commit directories directly in the export. `--backfill` walks reachable commits parents first and can take a revision range. Existing full snapshots and legacy seven-character snapshot directories remain readable. When a legacy tree matches, new commit metadata is written only at the full SHA. At or above `MATERIALIZE_MULTIPART_THRESHOLD` (default 8 MiB), snapshot uploads use multipart.

Snapshot objects and per-track commit records are created only if absent. A competing write succeeds only when the stored bytes match. The catalog index, checksum and refs remain mutable. `index.json.sha256` verifies its bytes and `refs.json` holds mutable refs. Repo names use `MATERIALIZE_REPO`, then `[storage].repo`, then the config directory or git checkout name. `snapshot` reads project settings from `--repo`. The post-commit hook skips disabled history storage. See [trajectory.md](trajectory.md) for agent logs.

## Verified backup

```bash
python -m materialize store backup --src-bucket design --dst-bucket archive \
  --src-prefix parts --dst-prefix saved/parts --manifest design.manifest.jsonl
python -m materialize store verify --src-bucket design --dst-bucket archive \
  --src-prefix parts --dst-prefix saved/parts --manifest design.manifest.jsonl
```

The tool streams full source and destination bytes for SHA-256 and size checks. Manifest entries use keys relative to the source prefix and record ETags for reference. Use `--dry-run` to list counts and sizes without reading bodies or writing reports. Backup defaults to timestamped manifest and summary files in the working directory. Reuse `--manifest` to resume. A verified row is skipped when the listed sizes and the destination SHA-256 still match the manifest. Use `--recheck` to hash the source again and report recorded keys missing from either store. Different destination contents require `--overwrite`. Overlapping prefixes in one bucket are refused. The tool never deletes objects.

`verify` reads both stores, compares both against the manifest, and reports new source keys as `unbacked`. Use `--allow-new` to let those keys pass. Either command exits nonzero for failed checks and emits a JSON summary. Use `--summary PATH` to save that summary.

The source uses the usual `S3_*` or `R2_*` settings. Set `MATERIALIZE_BACKUP_ACCESS_KEY_ID`, `MATERIALIZE_BACKUP_SECRET_ACCESS_KEY`, and `MATERIALIZE_BACKUP_ACCOUNT_ID` or `MATERIALIZE_BACKUP_ENDPOINT_URL` to override destination settings. Give the source token **Object Read** on the source bucket only and the destination token **Object Read and Write** on the destination bucket only.

For read-only browsing, use an R2 **Object Read only** token scoped to the one bucket. Set `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` in the environment or a gitignored `.env`, along with `R2_ACCOUNT_ID` (or `S3_ENDPOINT_URL`) and `R2_BUCKET` (or `S3_BUCKET`). Run `MATERIALIZE_STORAGE=r2 python -m materialize view` and open the printed `/browse` URL. If the backend is already configured, omit `MATERIALIZE_STORAGE=r2`. The browser lists and reads objects through the viewer server for CAD, slice, and metadata previews. For assembly placement, store an expanded planning JSON under `plans/` or pass a local file with `materialize view --placement FILE`. To view a full assembly before it is published, pass a local bundle with `materialize view --assembly-bundle DIR` (repeatable). That flag requires a configured store. `DIR/view.json` carries `git_sha` and `parts` (`id`, `mesh`, `transform` as a glTF Y-up matrix, optional `kind` of `printed` or `placeholder`, `color`, and `part` for the matching part folder). The viewer shows that bundle as the placement for any commit whose sha matches, draws placeholders as grey stand-ins with a legend, and writes nothing to the bucket. A `view.json` that lists parts is authoritative: only those parts appear. The browser keeps a full 40-character sha apart from a 7-character legacy folder, so an unknown sha is reported missing instead of showing the latest revision. A short ref that starts more than one revision, a 7-character legacy folder included, is reported ambiguous; use a longer sha. It lists `history/<repo>/snapshots/<sha40>/` next to `cad/v0/`, reads each `<history>/<repo>/index.json`, follows `slice.key` in part metadata, and reads `placement.json` beside a published assembly's `view.json`. The parts and history prefixes come from `[storage.prefixes]`.

### Browser annotations

**Annotate** in the CAD and Assembly views appends a note with the current camera and any model-surface points hit by the stroke. CAD notes use the exact object key. Assembly notes use the exact revision or published assembly prefix. A note is marked stale if its stored object size or ETag differs from the current object. Annotations are the browser's only writes.

Each note is one create-only JSON object at `annotations/v1/<scope_kind>/<scope_hash>/<created>-<id>.json`. The scope hash is the first 32 hexadecimal characters of SHA-256 of the exact scope, and the server generates the UTC timestamp and UUID.

- **Same bucket.** Use the viewer's existing bucket settings with an R2 **Object Read and Write** token scoped to that bucket.
- **Separate bucket.** Keep the viewer's main token **Object Read only**. Create a small bucket such as `project-annotations` and an **Object Read and Write** token scoped only to it. Set `MATERIALIZE_ANNOTATIONS_BUCKET`, `MATERIALIZE_ANNOTATIONS_ACCESS_KEY_ID`, and `MATERIALIZE_ANNOTATIONS_SECRET_ACCESS_KEY` in the environment or a gitignored `.env`. The annotations bucket uses the viewer's endpoint and region.

See the [annotation event format and workflow](annotations.md).

## Guarantees

- `publish` checks every key first and writes nothing if any key already exists with different bytes. The same bytes are a no-op.
- Snapshot keys are immutable in the same way. A writer must leave an existing object with different bytes in place. `pull` only reads them.
- `pull` hashes every file against `meta.json`, `manifest.json`, or `files.json`. It stages into a temporary directory and moves that directory into place only when every check passes. A mismatch leaves the destination unchanged and the command exits non-zero. `--sha` must be hexadecimal. A key segment of `..` is refused, and every written path stays under `--out`. A non-empty `--out` is replaced only when a sibling marker `.<name>.materialize-pull` lists every file in that directory with the sha256 this pull wrote. A marker left behind after the directory is deleted does not authorize a new folder at the same path, and a file the pull did not write is left in place. The marker is not a file inside the pull, so it cannot overwrite a restored object of the same name. Any `.git` directory or `.git` file under `--out`, including one in a subdirectory, is refused before anything is renamed.
- The bucket stays private. Browser access uses a short-lived SigV4 URL. `doctor` rejects a SigV2 URL.
- `publish` refuses a dirty git worktree unless you pass `--allow-dirty`.

## Agent quickstart

For a local project, follow the [quick start](../README.md#quick-start).
For your own R2 bucket, start outside the tool checkout with the R2 settings
above. Git needs a configured `user.name` and `user.email`.

```bash
# If Git has no identity yet, substitute your own name and email.
git config --global user.name "Your Name"
git config --global user.email "you@example.com"

python -m materialize init my-part --hook \
  --backend r2 \
  --bucket "$R2_BUCKET" \
  --account-id "$R2_ACCOUNT_ID" \
  --non-interactive
cd my-part
python -m materialize doctor
git add -A
git commit -m "Initial part with R2 storage"

python -m materialize build parts/clip/part.py --out jobs/clip
python -m materialize approve jobs/clip design
python -m materialize publish jobs/clip
python -m materialize snapshot
SHA=$(git rev-parse HEAD)
python -m materialize ls
python -m materialize pull clip --sha "$SHA" --out pulled/clip
python -m materialize pull --snapshot "$SHA" --out pulled/snapshot
```

`init` writes `materialize.toml` (backend and roots, not secrets); commit that file before `publish`. Do not pass access keys as flags. `$SHA` is the full 40-character commit sha from `git rev-parse HEAD`. A snapshot pull needs that full sha. A part pull also accepts a unique prefix of at least 7 hex characters. Anything that is not hex is rejected.
