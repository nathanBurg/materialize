"""Copy and independently verify object bytes without deleting store objects."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from botocore.exceptions import ClientError

from materialize.config import load_storage_settings, r2_endpoint, redact_credentials
from materialize.errors import CommandError
from materialize.storage import S3Store

CHUNK_SIZE = 8 * 1024 * 1024


def _now():
    return datetime.now(timezone.utc).isoformat()


def _prefix(value):
    return value.rstrip("/") + "/" if value else ""


def _identity(store):
    if hasattr(store, "bucket"):
        endpoint = getattr(getattr(store.client, "meta", None), "endpoint_url", "")
        url = urlsplit(endpoint or "")
        endpoint = f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}{url.path}" if url.netloc else ""
        return ["s3", store.bucket, endpoint]
    if hasattr(store, "root"):
        return ["local", str(store.root.resolve())]
    return None


def _objects(store, prefix):
    return {item.key[len(prefix):]: item for item in store.list_objects(prefix)}


def _digest(store, key, chunk_size, output=None):
    digest = hashlib.sha256()
    size = 0
    with store.open_object(key) as body:
        while chunk := body.read(chunk_size):
            digest.update(chunk)
            size += len(chunk)
            if output is not None:
                output.write(chunk)
    return size, digest.hexdigest()


def _manifest(path, required=False, *, scope=None):
    latest = {}
    if not required and not path.exists():
        return latest
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                key = row["key"]
                if not isinstance(key, str):
                    raise ValueError("key must be a string")
                if scope is None or row.get("scope", scope) == scope:
                    latest[key] = row
            except (ValueError, TypeError, KeyError) as exc:
                raise CommandError(f"invalid manifest {path} at line {number}: {exc}") from exc
    return latest


def _report(started, objects):
    return {
        "started": started,
        "object_count": len(objects),
        "total_bytes": sum(item.size for item in objects.values()),
        "verified": 0,
        "copied": 0,
        "skipped": 0,
        "mismatches": [],
        "missing": [],
        "failed": [],
        "unbacked": [],
    }


def _finish(report, summary=None, *, allow_new=False):
    report["finished"] = _now()
    report["ok"] = not (
        report["mismatches"] or report["missing"] or report["failed"]
        or (report["unbacked"] and not allow_new)
    )
    if summary is not None:
        Path(summary).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def _paths(manifest, summary):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    manifest = Path(manifest or f"backup-{stamp}.manifest.jsonl")
    summary = Path(summary or f"backup-{stamp}.summary.json")
    if manifest.resolve() == summary.resolve() or (
        manifest.exists() and summary.exists() and manifest.samefile(summary)
    ):
        raise CommandError("manifest and summary must be separate files")
    return manifest, summary


def _record_result(report, row):
    if row["verified"]:
        report["verified"] += 1
    else:
        report[row["issue"]].append({"key": row["key"], "error": row["error"]})


def backup(
    src, dst, *, src_prefix="", dst_prefix="", manifest=None, summary=None,
    dry_run=False, recheck=False, overwrite=False, concurrency=4, chunk_size=CHUNK_SIZE,
):
    """Stores expose list_objects, stat_object, open_object and write_object."""
    started = _now()
    if concurrency < 1 or chunk_size < 1:
        raise CommandError("concurrency and chunk size must be positive")
    src_prefix, dst_prefix = _prefix(src_prefix), _prefix(dst_prefix)
    source, destination = _identity(src), _identity(dst)
    # A bucket name can identify the same store through different endpoints.
    same_bucket = source and destination and source[:2] == destination[:2]
    if (src is dst or same_bucket) and (
        src_prefix.startswith(dst_prefix) or dst_prefix.startswith(src_prefix)
    ):
        raise CommandError("source and destination have overlapping prefixes in the same store")
    if source and destination and source[0] == destination[0] == "local":
        src_path = (src.root / src_prefix).resolve()
        dst_path = (dst.root / dst_prefix).resolve()
        if src_path == dst_path or src_path in dst_path.parents or dst_path in src_path.parents:
            raise CommandError("source and destination have overlapping local paths")

    manifest, summary = _paths(manifest, summary)
    scope = [source, src_prefix, destination, dst_prefix]
    previous = _manifest(manifest, scope=scope)
    objects = _objects(src, src_prefix)
    report = _report(started, objects)

    def recorded(key, item):
        row = previous.get(key, {})
        return row.get("verified") is True and row.get("size") == item.size

    report["already_verified"] = sum(recorded(key, item) for key, item in objects.items())
    if dry_run:
        return _finish(report)

    dest_objects = _objects(dst, dst_prefix)
    if recheck:
        for key in sorted(previous):
            missing_src = key not in objects
            missing_dst = key not in dest_objects
            if not (missing_src or missing_dst):
                continue
            if missing_src and missing_dst:
                error = "source and destination objects are missing"
            elif missing_src:
                error = "source object is missing"
            else:
                error = "destination object is missing"
            report["missing"].append({"key": key, "error": error})

    mismatch = "destination size or sha256 differs; use --overwrite to replace"

    def copy(entry):
        key, item = entry
        target = dest_objects.get(key)
        row = {
            "key": key, "size": item.size, "sha256": None,
            "src_etag": item.etag, "dst_etag": target.etag if target else None,
            "verified": False, "scope": scope,
        }
        copied = False
        src_key, dst_key = src_prefix + key, dst_prefix + key
        try:
            digest = previous.get(key, {}).get("sha256")
            if digest and not recheck and recorded(key, item) and target is not None and target.size == item.size:
                try:
                    existing = _digest(dst, dst_key, chunk_size)
                except FileNotFoundError:
                    target = None
                else:
                    if existing == (item.size, digest):
                        return None, False
                    if not overwrite:
                        row["sha256"] = digest
                        raise ValueError(mismatch)
            with tempfile.TemporaryFile() as stream:
                actual = _digest(src, src_key, chunk_size, stream)
                row["sha256"] = actual[1]
                if actual[0] != item.size:
                    raise ValueError("source size differs from listing")
                if target is not None:
                    try:
                        existing = _digest(dst, dst_key, chunk_size)
                    except FileNotFoundError:
                        target = None
                    else:
                        if existing == actual and target.size == actual[0]:
                            row["verified"] = True
                        elif not overwrite:
                            raise ValueError(mismatch)
                if not row["verified"]:
                    stream.seek(0)
                    dst.write_object(dst_key, stream, item.size, overwrite)
                    copied = True
                    stored = dst.stat_object(dst_key)
                    row["dst_etag"] = stored.etag
                    verified = _digest(dst, dst_key, chunk_size)
                    if stored.size != item.size or verified != actual:
                        raise ValueError("destination size or sha256 differs after copy")
                    row["verified"] = True
        except FileNotFoundError as exc:
            row.update(issue="missing", error=str(exc))
        except (ValueError, FileExistsError) as exc:
            row.update(issue="mismatches", error=str(exc))
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"412", "PreconditionFailed", "ConditionalRequestConflict"}:
                row.update(issue="mismatches", error="destination appeared during copy")
            else:
                row.update(issue="failed", error=str(exc))
        except Exception as exc:
            row.update(issue="failed", error=str(exc))
        if "error" in row:
            row["error"] = redact_credentials(row["error"])
        row["verified_at"] = _now()
        return row, copied

    with manifest.open("a", encoding="utf-8") as log, ThreadPoolExecutor(max_workers=concurrency) as pool:
        for row, copied in pool.map(copy, objects.items()):
            if row is None:
                report["skipped"] += 1
                continue
            report["copied"] += int(copied)
            _record_result(report, row)
            log.write(json.dumps(row) + "\n")
            log.flush()

    report.update(manifest=str(manifest), summary=str(summary))
    return _finish(report, summary)


def verify(src, dst, *, manifest, src_prefix="", dst_prefix="", summary=None,
           allow_new=False, chunk_size=CHUNK_SIZE):
    """Check the latest manifest entry for each key against both stores."""
    started = _now()
    if chunk_size < 1:
        raise CommandError("chunk size must be positive")
    src_prefix, dst_prefix = _prefix(src_prefix), _prefix(dst_prefix)
    if summary is not None:
        _paths(manifest, summary)
    rows = _manifest(Path(manifest), required=True)
    originals = _objects(src, src_prefix)
    copies = _objects(dst, dst_prefix)
    report = _report(started, originals)
    report["manifest_count"] = len(rows)
    report["manifest"] = str(manifest)
    report["unbacked"] = sorted(originals.keys() - rows.keys())
    for key, row in rows.items():
        expected = row.get("size"), row.get("sha256")
        good = row.get("verified") is True
        if not good:
            report["failed"].append({"key": key, "error": "manifest entry is unverified"})
        for label, store, prefix, objects in (
            ("source", src, src_prefix, originals),
            ("destination", dst, dst_prefix, copies),
        ):
            try:
                if key not in objects:
                    raise FileNotFoundError(prefix + key)
                actual = _digest(store, prefix + key, chunk_size)
                if actual != expected or objects[key].size != expected[0]:
                    raise ValueError("size or sha256 differs from manifest")
            except FileNotFoundError:
                report["missing"].append({"key": key, "error": f"{label} object is missing"})
                good = False
            except ValueError as exc:
                report["mismatches"].append({"key": key, "error": redact_credentials(f"{label}: {exc}")})
                good = False
            except Exception as exc:
                report["failed"].append({"key": key, "error": redact_credentials(f"{label}: {exc}")})
                good = False
        report["verified"] += int(good)
    if summary is not None:
        report["summary"] = str(summary)
    return _finish(report, summary, allow_new=allow_new)


def add_parser(sub):
    store = sub.add_parser("store", help="back up and verify storage objects")
    actions = store.add_subparsers(dest="store_action", required=True)
    for action in ("backup", "verify"):
        parser = actions.add_parser(action)
        for side in ("src", "dst"):
            parser.add_argument(f"--{side}-bucket", required=True)
            parser.add_argument(f"--{side}-prefix", default="")
        parser.add_argument("--manifest", type=Path, required=action == "verify")
        parser.add_argument("--summary", type=Path)
        if action == "backup":
            parser.add_argument("--dry-run", action="store_true")
            parser.add_argument("--recheck", action="store_true")
            parser.add_argument("--overwrite", action="store_true")
            parser.add_argument("--concurrency", type=int, default=4)
        else:
            parser.add_argument("--allow-new", action="store_true")


def execute(args):
    settings = load_storage_settings()
    if settings.backend not in {"s3", "r2"}:
        settings.backend = "r2" if settings.account_id and not settings.endpoint else "s3"
    if settings.backend == "r2" and not settings.endpoint and settings.account_id:
        settings.endpoint = r2_endpoint(settings.account_id)
    source = replace(settings, bucket=args.src_bucket)
    account = os.environ.get("MATERIALIZE_BACKUP_ACCOUNT_ID")
    endpoint = os.environ.get("MATERIALIZE_BACKUP_ENDPOINT_URL")
    destination = replace(
        settings,
        bucket=args.dst_bucket,
        endpoint=endpoint or (r2_endpoint(account) if account else source.endpoint),
        region="auto" if account and not endpoint else source.region,
        access_key=os.environ.get("MATERIALIZE_BACKUP_ACCESS_KEY_ID") or source.access_key,
        secret_key=os.environ.get("MATERIALIZE_BACKUP_SECRET_ACCESS_KEY") or source.secret_key,
    )
    src = S3Store.from_settings(source)
    dst = S3Store.from_settings(destination)
    options = {
        "src_prefix": args.src_prefix, "dst_prefix": args.dst_prefix,
        "manifest": args.manifest, "summary": args.summary,
    }
    if args.store_action == "verify":
        return verify(src, dst, **options, allow_new=args.allow_new)
    return backup(
        src, dst, **options, dry_run=args.dry_run, recheck=args.recheck,
        overwrite=args.overwrite, concurrency=args.concurrency,
    )
