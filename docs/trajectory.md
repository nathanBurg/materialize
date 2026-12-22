# Agent trajectory logs

The materialize CLI can record each invocation as one JSONL record. These
sessions can train small open-weight models that drive materialize. The
record keeps the prompt, the command, the job status, and the files that
changed. It does not keep environment values or live credentials.

Logging is on unless `MATERIALIZE_TRAJECTORY_LOG=0`. A failure while writing
or uploading the log does not change the wrapped command's stdout, stderr, or
exit code.

## Where the log lives

Local path:

```text
~/.materialize/logs/agent/<session_id>.jsonl
```

`MATERIALIZE_TRAJECTORY_DIR` replaces `~/.materialize/logs/agent`. The session
id is the file name. A second file, `<session_id>.meta.json`, stores the
prompt id and the header flag. `shell-sessions.json` in that directory maps
the parent process id to the session id so a shell reuses one session.

R2 object key:

```text
logs/agent/<session_id>.jsonl
```

When `[storage.history]` is set, the log is uploaded through that store. A
disabled history store does not upload. `R2_BUCKET` does not replace the
history bucket, and it does not replace `[storage.artifacts].bucket`.

When no history store is configured, the legacy path chooses a bucket in this
order:

1. `R2_BUCKET`
2. `MATERIALIZE_TRAJECTORY_BUCKET`
3. `bucket` in the `[trajectory]` table

That legacy upload uses the S3-compatible API. It does not use the artifact
store (`S3_BUCKET` and the artifact prefix), which publishes part files under
a different layout.

`log end` writes the final record and uploads. `materialize log upload`
uploads the current file without ending the session. Both commands exit 0
when credentials are missing or the network fails. The local file stays in
place. The JSON result has `upload.uploaded: false` and `upload.reason` of
`missing_credentials` or `upload_failed`.

The upload is idempotent. The object is sent again only when the bytes
differ. After `log end` or `log upload` returns, a second put of the same key
includes the record for that command, so the object matches the local file.

## Session id

`MATERIALIZE_SESSION_ID` sets the id. Cloud agents should set it to the run
id. When it is unset, the CLI generates a uuid4 and stores it in
`shell-sessions.json` under the parent process id. Later commands in that
shell reuse it. A new shell gets a new id.

Ids are limited to letters, digits, `.`, `_`, and `-`, up to 200 characters,
so the id cannot escape the log directory.

## How a cloud agent starts and ends a session

Set the session, the project, and the R2 credentials in the environment. Put
the prompt in a file so it is not passed as an argument. Then bracket the
work with `log start` and `log end`.

```bash
export MATERIALIZE_SESSION_ID="$RUN_ID"
export MATERIALIZE_AGENT_NAME="${AGENT_NAME:-cloud-agent}"
export MATERIALIZE_AGENT_MODEL="${AGENT_MODEL:-}"
export MATERIALIZE_PROJECT=my-project
export MATERIALIZE_REPO=example/hardware
export R2_BUCKET="$R2_BUCKET"
export R2_ACCOUNT_ID="$R2_ACCOUNT_ID"
export R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
export R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"

materialize log start --prompt-file "$PROMPT_FILE" --agent "$MATERIALIZE_AGENT_NAME"
# build, approve, slice, publish, print, and any other materialize command
materialize log end --outcome success --qa-verdict pass
```

`--outcome` is required. `--qa-verdict` is optional. Typical outcomes are
`success`, `failure`, and `abandoned`. Typical verdicts are `pass` and `fail`.
Any other short string is stored as given, after redaction.

If the prompt is already in the environment, skip `log start`. The first
materialize command writes the header from `MATERIALIZE_AGENT_PROMPT`, then
writes its own command record. Call `log end` when the run is finished so the
final record and the upload still happen.

```bash
export MATERIALIZE_AGENT_PROMPT="$(cat "$PROMPT_FILE")"
materialize build examples/stage_clip/part.py --out jobs/stage_clip
materialize log end --outcome success --qa-verdict pass
```

`log start --prompt-file` wins over `MATERIALIZE_AGENT_PROMPT` when both are
set. `--agent` and `--model` win over the environment for that header.

Turn the recorder off for a process that must not write a log:

```bash
export MATERIALIZE_TRAJECTORY_LOG=0
```

`false`, `no`, and `off` are also accepted. With the switch off, normal
commands do not create a log file, and `log start`, `log end`, and `log upload`
exit 0 with `"logged": false`.

## Project file

A checkout can name its project and bucket without exporting them. The CLI
walks from the working directory up to the git root and reads the first
`materialize.toml`.

```toml
[trajectory]
project = "my-project"
bucket = "my-bucket"
```

`[project] name` is used as the project when `[trajectory] project` is absent.
`[project] bucket` is used when `[trajectory] bucket` is absent. Environment
variables still win.

## Environment variables

| Variable | Role |
| --- | --- |
| `MATERIALIZE_TRAJECTORY_LOG` | `0` turns logging off. Unset means on. |
| `MATERIALIZE_TRAJECTORY_DIR` | Directory for `<session_id>.jsonl`. Default `~/.materialize/logs/agent`. |
| `MATERIALIZE_SESSION_ID` | Session id. Unset: uuid4 stored for this shell. |
| `MATERIALIZE_PROMPT_ID` | Prompt id. Unset: uuid4 written on the header. |
| `MATERIALIZE_AGENT_PROMPT` | Prompt text for an automatic header, or for `log start` without `--prompt-file`. |
| `MATERIALIZE_AGENT_NAME` | Agent name on the header. `MATERIALIZE_AGENT` is the fallback. Default is the host name. |
| `MATERIALIZE_AGENT_MODEL` | Model name on the header when it is known. `MATERIALIZE_MODEL` is the fallback. |
| `MATERIALIZE_PROJECT` | Project field on every record. |
| `MATERIALIZE_REPO` | `owner/name` override. Default is the origin slug. |
| `MATERIALIZE_TRAJECTORY_BUCKET` | R2 bucket when `R2_BUCKET` is unset. |
| `R2_BUCKET` | Your bucket name. Use your own bucket unless the owner of a shared bucket says so. |
| `R2_ACCESS_KEY_ID` | R2 access key id. The value is never written to the log. |
| `R2_SECRET_ACCESS_KEY` | R2 secret key. The value is never written to the log. |
| `R2_ENDPOINT_URL` | S3 endpoint, `https://<account>.r2.cloudflarestorage.com`. |
| `R2_ACCOUNT_ID` | Builds that endpoint when `R2_ENDPOINT_URL` is unset. |
| `R2_REGION` | Optional. Default `auto`. |

`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and either `R2_ENDPOINT_URL` or
`R2_ACCOUNT_ID` are required before an upload is attempted. The secret is
handed to the S3 client and is not copied into the JSONL record. Other
environment values are not read into the log at all. `env_keys_set` is the
list of names only.

## Redaction

Before a string is written, these patterns are replaced with `[REDACTED]`:

- AWS access key ids (`AKIA` or `ASIA` plus 16 letters or digits)
- GitHub tokens (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`)
- `Bearer` tokens
- `sk-` keys
- PEM private key blocks
- `key=value` and `key: value` (including JSON) when the key looks secret:
  `secret`, `token`, `password`, `passwd`, `credential`, `authorization`,
  `api_key`, `access_key`, `private_key`, and the same words with `_` or `-`
- userinfo passwords in URLs (`scheme://user:password@host`)

The same scrub runs on argv, stdout, stderr, the prompt, the project, the
repo, the branch, job ids, and upload errors. A flag whose name looks secret
(`--token`, `--password`, `--token=...`) drops the value. `tokenizer=...` is
left alone. The origin URL is not stored. Only the `owner/name` slug is, and
any userinfo on that URL is removed before the slug is parsed.

## Record schema

Timestamps are UTC ISO 8601 with microsecond precision and a `Z` suffix.
`head_sha` is the full 40 character git sha, or null when the working
directory is not a git checkout. `cmd` is the argument list after the program
name. `files_written` lists files whose bytes changed. Each item has `path`,
`size`, and `sha256`. Paths under the working directory are relative. The
watched directories are the job path for `approve`, `retry`, `slice`,
`publish`, and `print`; `--out` for `build` and `manufacture`;
`MATERIALIZE_STORAGE_ROOT` for `publish`, `print`, and `manufacture`; and
`MATERIALIZE_RUNS` for `print` when it is set.

When stdout is JSON, the record has `stdout_json` and no `stdout_tail`. One
JSON value is stored as that value. Several JSON lines are stored as a list.
Anything else is `stdout_tail`, the last 8192 characters. Binary stdout with
no text is `[binary N bytes]`. The bytes are not stored. `stderr_tail` is
always present and is the last 8192 characters of stderr.

`job_id`, `job_path`, `job_status_before`, and `job_status_after` are null
when the command does not take a job directory or `--out`. `job_id` is the
`name` in `job.json` when that file exists.

### Header (`session_start`)

Written by `materialize log start` or, once per session, by the first command
when `MATERIALIZE_AGENT_PROMPT` is set.

| Field | Meaning |
| --- | --- |
| `type` | `session_start` |
| `session_id` | Session id |
| `prompt_id` | Id for this prompt |
| `ts` | Start time |
| `prompt` | Prompt text, redacted. Longer than 100000 characters is truncated. |
| `agent` | Agent name, or the host name |
| `host` | Host name |
| `model` | Model name, or null when it is not known |
| `project` | Project name |
| `repo` | `owner/name` or the checkout directory name |
| `branch` | Current branch |
| `head_sha` | Full git sha, or null |

### Command

Appended after every invocation, including `log start`, `log end`, and `log upload`.

| Field | Meaning |
| --- | --- |
| `type` | `command` |
| `session_id` | Session id |
| `prompt_id` | Current prompt id, or null before a header |
| `ts` | Time the record was written |
| `project`, `repo`, `branch`, `head_sha` | Same as the header, read again so a later commit shows up |
| `cmd` | Argument vector |
| `cwd` | Working directory |
| `env_keys_set` | Environment variable names, sorted |
| `stdout_json` | Parsed stdout when it is JSON |
| `stdout_tail` | Stdout tail when it is not JSON |
| `stderr_tail` | Stderr tail |
| `exit_code` | Process exit code |
| `duration_ms` | Command time in milliseconds, excluding the log write |
| `job_id` | Job name, or null |
| `job_path` | Job directory or `--out`, or null |
| `job_status_before` | `job.json` status before the command, or null |
| `job_status_after` | Status after the command, or null |
| `files_written` | `{path, size, sha256}` for files whose bytes changed |

### Final record (`session_end`)

Written by `materialize log end --outcome ... [--qa-verdict ...]`.

| Field | Meaning |
| --- | --- |
| `type` | `session_end` |
| `session_id` | Session id |
| `prompt_id` | Current prompt id, or null |
| `ts` | End time |
| `outcome` | The `--outcome` value |
| `qa_verdict` | The `--qa-verdict` value, or null |
| `project`, `repo`, `branch`, `head_sha` | Checkout at the end of the session |

## Example session

This is one complete session: header, a successful approve, a failed command
whose argument was redacted, and the final record. A live log also lists
every environment name in `env_keys_set`. The list below is shortened so the
example stays readable. Hashes illustrate the field.

```jsonl
{"type":"session_start","session_id":"4f1c0b2e-7a6d-4c3e-9b1a-2d8e5f0a6c31","prompt_id":"9c2e6a10-1b4d-4e7f-8a21-0d5c6b7e8f90","ts":"2026-11-18T04:17:00.123456Z","prompt":"Approve the clip, then stop if the slice hash does not match.\nAuthorization: Bearer [REDACTED]\n","agent":"cloud-agent","host":"builder-1","model":"grok-small","project":"example-project","repo":"example/hardware","branch":"main","head_sha":"0123456789abcdef0123456789abcdef01234567"}
{"type":"command","session_id":"4f1c0b2e-7a6d-4c3e-9b1a-2d8e5f0a6c31","prompt_id":"9c2e6a10-1b4d-4e7f-8a21-0d5c6b7e8f90","ts":"2026-11-18T04:17:01.200000Z","project":"example-project","repo":"example/hardware","branch":"main","head_sha":"0123456789abcdef0123456789abcdef01234567","cmd":["approve","jobs/clip","design"],"cwd":"/work/example-hardware","env_keys_set":["HOME","MATERIALIZE_AGENT_NAME","MATERIALIZE_PROJECT","MATERIALIZE_SESSION_ID","PATH","R2_ACCESS_KEY_ID","R2_ACCOUNT_ID","R2_BUCKET","R2_SECRET_ACCESS_KEY"],"stdout_json":{"ok":true,"command":"approve","job":"jobs/clip","status":"design_approved","stage":"design"},"stderr_tail":"","exit_code":0,"duration_ms":18,"job_id":"clip","job_path":"jobs/clip","job_status_before":"draft","job_status_after":"design_approved","files_written":[{"path":"jobs/clip/job.json","size":43,"sha256":"dd214e8ca90ab1f7e52804a43e885410cfe102819b8cf9d464dbe306d70e3139"}]}
{"type":"command","session_id":"4f1c0b2e-7a6d-4c3e-9b1a-2d8e5f0a6c31","prompt_id":"9c2e6a10-1b4d-4e7f-8a21-0d5c6b7e8f90","ts":"2026-11-18T04:17:02.400000Z","project":"example-project","repo":"example/hardware","branch":"main","head_sha":"0123456789abcdef0123456789abcdef01234567","cmd":["approve","--token","[REDACTED]","jobs/missing","design"],"cwd":"/work/example-hardware","env_keys_set":["HOME","MATERIALIZE_AGENT_NAME","MATERIALIZE_PROJECT","MATERIALIZE_SESSION_ID","PATH","R2_ACCESS_KEY_ID","R2_ACCOUNT_ID","R2_BUCKET","R2_SECRET_ACCESS_KEY"],"stdout_json":{"ok":false,"command":"approve","error":"no job.json in jobs/missing"},"stderr_tail":"","exit_code":1,"duration_ms":4,"job_id":"missing","job_path":"jobs/missing","job_status_before":null,"job_status_after":null,"files_written":[]}
{"type":"session_end","session_id":"4f1c0b2e-7a6d-4c3e-9b1a-2d8e5f0a6c31","prompt_id":"9c2e6a10-1b4d-4e7f-8a21-0d5c6b7e8f90","ts":"2026-11-18T04:18:10.000000Z","outcome":"success","qa_verdict":"pass","project":"example-project","repo":"example/hardware","branch":"main","head_sha":"0123456789abcdef0123456789abcdef01234567"}
```
