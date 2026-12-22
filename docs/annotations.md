# Annotations

An **annotation** is a note and a saved view of an exact model object or assembly
revision. An **event** records a reply, a request for a fix, a link to a fix,
resolution, or reopening. The thread determines the annotation's **status**.
A **pending** annotation has status `fix_requested`.

In Browse, choose **Annotate**, draw a loop, and write a note. **Save** creates
the annotation. **Fix this** also requests a fix. Expand a saved annotation
to read its thread, comment, resolve it, or reopen it. Resolved loops stay
selectable. The viewer polls while visible and counts unread events from
other actors.

## Version 1 storage and schemas

```text
annotations/v1/<scope_kind>/<scope_hash>/<created>-<id>.json
annotations/v1/<scope_kind>/<scope_hash>/events/<annotation_id>/<created>-<event_id>.json
```

`scope_hash` is the first 32 lowercase hex characters of SHA-256 of the exact
UTF-8 scope. Filenames encode UTC as `YYYYMMDDTHHMMSSffffffZ`. The server
generates IDs and creation times. Writers only create objects. Readers ignore
unknown fields and let unknown event types leave status alone. An incompatible
schema change uses version 2 and the prefix `annotations/v2/`.

### Annotation object

| Field | Value |
| --- | --- |
| `version` | Integer `1` |
| `id` | UUID4 as 32 lowercase hex characters |
| `created` | ISO 8601 timestamp in UTC |
| `note` | Note text, up to 4,000 characters |
| `target` | Exact model or assembly revision and object fingerprint |
| `view` | Camera, canvas, stroke, and model-surface points |

| Target field | Value |
| --- | --- |
| `scope_kind` | `object` or `commit` |
| `scope` | Exact object key for `object`, exact revision prefix for `commit` |
| `part_key` | Part prefix or null |
| `part_id` | Part name or null |
| `instance` | Assembly instance or null. Older records may omit it. |
| `object` | `{key, size, etag}`. Size is the byte count. |
| `commit` | Revision identifier or null |

| View field | Value |
| --- | --- |
| `camera` | `{position, target, up, fov, aspect}`. The first three are 3D vectors. |
| `canvas` | `{w, h}` in pixels |
| `stroke` | Up to 400 normalized `[x, y]` pairs |
| `hits` | One entry per stroke point, either null or `{p, part_id, instance}` with a 3D point `p` |
| `surface_loop` | Non-null hit points in stroke order |

### Event object

| Field | Value |
| --- | --- |
| `version` | Integer `1` |
| `id` | UUID4 as 32 lowercase hex characters |
| `annotation_id` | ID of an existing annotation in the same scope |
| `scope_kind`, `scope` | Exact values from the annotation target |
| `type` | `fix_requested`, `comment`, `fix_linked`, `resolved`, or `reopened` |
| `actor` | 1 to 200 printable characters. Use `human:<name>` or `agent:<name>` by convention. |
| `created` | ISO 8601 timestamp in UTC |
| `note` | Optional text, up to 4,000 characters |
| `links` | Optional array of up to 10 link objects |

| Link field | Value |
| --- | --- |
| `kind` | `pr`, `commit`, `slice`, `model`, `object`, or `url` |
| `url` | HTTP or HTTPS URL, up to 2,000 characters. Supply exactly one of `url` and `key`. |
| `key` | Valid store object key |
| `label` | Optional display text, up to 200 characters |

Status starts as `open`, including for existing annotations without events.
In timestamp and ID order, `fix_requested`, `fix_linked`, and `resolved`
set the status to the corresponding value. `reopened` sets it to `open`.
Comments and unknown event types leave it unchanged. Reads consider the
newest 500 event keys per scope. Staleness is tracked separately by comparing
the fingerprint with the current object.

## CLI reference

Run these subcommands as `python -m materialize annotations <subcommand>`.
Commands using an ID accept a unique prefix of at least eight hexadecimal
characters. With `--json`, stdout contains one JSON object or array.

| Subcommand | Output and options |
| --- | --- |
| `pending [--json] [--exec CMD] [--timeout SECONDS] [--viewer-url URL]` | Pending annotations, oldest request first. JSON is an array of annotation records with derived fields, `request` (latest fix request), `thread`, and `viewer_url`. |
| `show ID [--json] [--full] [--viewer-url URL]` | The annotation, derived fields, thread, and viewer URL. JSON includes stroke and hit arrays when both `--json` and `--full` are set. |
| `post ID --type TYPE [--note TEXT] [--url URL ...] [--link KIND=URL_OR_KEY ...] [--actor NAME] [--json]` | Appends one event. JSON is the created event object. `--url` uses kind `pr` for pull request URLs and `url` otherwise. |
| `resolve ID [--note TEXT] [--actor NAME] [--json]` | Shorthand for posting a `resolved` event. |
| `list [--status open\|fix_requested\|fix_linked\|resolved\|all] [--json]` | Lists annotations, defaulting to `all`. JSON is an array of annotation records with derived fields and threads. |

Derived fields are `status`, `event_count`, and `last_event`. The last event
summary is null or `{created, actor, type}`. Exit code `0` means success.
Exit code `1` means a command error or a worker failure. Runtime command errors
return one JSON error object with `--json`.

| Environment variable | Use |
| --- | --- |
| `MATERIALIZE_ACTOR` | Default event actor. The viewer falls back to `human:<OS login>`. CLI writes fall back to `agent:cli`. |
| `MATERIALIZE_VIEW_URL` | Viewer base URL, default `http://127.0.0.1:8765`. `--viewer-url` takes precedence. |
| `MATERIALIZE_ANNOTATIONS_BUCKET` | Optional separate S3 or R2 bucket for annotations. |
| `MATERIALIZE_ANNOTATIONS_ACCESS_KEY_ID`, `MATERIALIZE_ANNOTATIONS_SECRET_ACCESS_KEY` | Credentials for the separate bucket. |

The CLI and viewer use the main store unless a separate annotations bucket
is configured. `MATERIALIZE_STORAGE=local` works with the filesystem backend
without Cloudflare. For R2, use an **Object Read and Write** token scoped to
the annotation store. [Storage configuration](storage.md#browser-annotations)

## Worker recipe

Poll `annotations pending --json`, make the fix with a script, an agent, or CI,
and post `fix_linked` with a pull request or commit URL. A reviewer verifies
the fix and chooses **Resolve** in the viewer or runs `annotations resolve ID`.

This polling loop uses a placeholder worker that takes a pending record on
stdin and prints a pull request or commit URL after a successful fix.

```sh
while :; do
  python -m materialize annotations pending --json | jq -c '.[]' |
    while IFS= read -r record; do
      id=$(printf '%s\n' "$record" | jq -r '.id')
      if url=$(printf '%s\n' "$record" | ./fix.sh) && [ -n "$url" ]; then
        python -m materialize annotations post "$id" --type fix_linked \
          --url "$url" --note "Ready for review"
      fi
    done
  sleep 30
done
```

For a worker that posts its own events, the CLI can run it once per pending
request. It splits the command with shell-style quoting and runs it directly.

```sh
python -m materialize annotations pending --json --exec './fix.sh' --timeout 3600
```

The worker receives the record on stdin plus `MATERIALIZE_ANNOTATION_ID`,
`MATERIALIZE_ANNOTATION_NOTE`, `MATERIALIZE_ANNOTATION_OBJECT_KEY`,
`MATERIALIZE_ANNOTATION_COMMIT`, `MATERIALIZE_ANNOTATION_PART`, and
`MATERIALIZE_ANNOTATION_URL`. The CLI reports each worker's `exit_code`
and discards worker output. A timeout reports `124` and a launch error
reports `127`. The CLI appends no events when dispatching workers. Multiple
pollers can see the same pending request, so coordinate workers if they share
a queue.

## Viewer API and security

| Route | Purpose |
| --- | --- |
| `GET /api/annotations/status` | Storage status and viewer actor |
| `GET /api/annotations?scope_kind=…&scope=…` | Annotations with derived fields |
| `GET /api/annotations/events?scope_kind=…&scope=…&since=…` | `{events, actor}`. Optional `since` is an ISO timestamp and excludes events at or before it. |
| `POST /api/annotations` | Create an annotation with `version`, `note`, `target`, and `view` |
| `POST /api/annotations/events` | Append an event with `annotation_id`, `scope_kind`, `scope`, `type`, and optional `note` and `links` |

The two annotation POST routes are the viewer's only write endpoints. They
require a matching Origin, the viewer token when configured, and JSON no
larger than 256 KB. The server supplies the viewer actor. Events are
create-only. The viewer renders only HTTP(S) links and opens object keys in
Browse.
