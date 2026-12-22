"""Storage backends for logical object keys.

Local files hardlink to blobs/<sha[:2]>/<sha>. S3 writes directly to
the logical key. The bucket stays
private. The viewer mints short-lived SigV4 presigned GET URLs when it
serves an S3 store to a browser. R2 rejects SigV2.
"""

import errno
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from materialize.errors import CommandError
from materialize.meta import sha256_bytes

CONFLICT_RETRIES = 4
_CONDITIONAL_PUT_OK: set[tuple] = set()
_NO_LINK = {errno.EPERM, errno.ENOTSUP, errno.EXDEV, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)}


def ensure_conditional_put(store) -> None:
    """On an S3 or R2 store, once per process and backend, fail if If-None-Match is ignored."""
    if not isinstance(store, S3Store):
        return
    token = (store.bucket, id(store.client))
    if token in _CONDITIONAL_PUT_OK or getattr(store, "_conditional_put_ok", False):
        store._conditional_put_ok = True
        _CONDITIONAL_PUT_OK.add(token)
        return
    key = f"ids/.probe-{uuid.uuid4().hex}"
    body = b"materialize-conditional-put-probe\n"
    try:
        store.client.put_object(Bucket=store.bucket, Key=key, Body=body, ContentType="application/json")
        try:
            store.client.put_object(
                Bucket=store.bucket, Key=key, Body=body, ContentType="application/json", IfNoneMatch="*"
            )
        except Exception as exc:
            error = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or "")
            if error in {"PreconditionFailed", "412", "ConditionalRequestConflict"}:
                store._conditional_put_ok = True
                _CONDITIONAL_PUT_OK.add(token)
                return
            raise CommandError(
                f"could not verify If-None-Match on the artifact store: {error or exc.__class__.__name__}"
            ) from exc
        raise CommandError("backend ignores If-None-Match; registry writes are not safe")
    finally:
        try:
            store.client.delete_object(Bucket=store.bucket, Key=key)
        except Exception:
            pass



def validate_object_key(key: str, label: str = "object key") -> None:
    if not isinstance(key, str) or "\\" in key:
        raise CommandError(f"invalid {label}: {key!r}")
    if any(segment in {"", ".", ".."} or ":" in segment for segment in key.split("/")):
        raise CommandError(f"invalid {label}: {key!r}")


def _exclusive_key(key: str) -> None:
    if not key.startswith(("annotations/v1/", "ids/")):
        raise CommandError("put_if_absent is only for annotations/v1/ and ids/ keys")
    validate_object_key(key, "storage key")


class ObjectStat:
    def __init__(self, key: str, size: int, etag: str, modified: float):
        self.key = key
        self.size = int(size)
        self.etag = str(etag or "").strip('"')
        self.modified = float(modified)


def _local_etag(info):
    return f"{info.st_ino:x}-{info.st_mtime_ns:x}"


class LocalStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def put(self, key: str, data: bytes) -> str:
        dest = self._stream_path(key)
        digest = sha256_bytes(data)
        blob_key = f"blobs/{digest[:2]}/{digest}"
        blob = self._stream_path(blob_key)
        blob.parent.mkdir(parents=True, exist_ok=True)
        if not blob.exists():
            tmp = self._stream_path(blob_key + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(blob)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() or dest.is_symlink():
            if dest.is_file() and sha256_bytes(dest.read_bytes()) == digest:
                return digest
            dest.unlink()
        try:
            os.link(blob, dest)
        except OSError:
            shutil.copy2(blob, dest)
        return digest

    def get(self, key: str) -> bytes:
        data = self.read(key)
        if data is None:
            raise CommandError(f"missing object {key}")
        return data

    def read(self, key: str) -> bytes | None:
        path = self._stream_path(key)
        if not path.is_file():
            return None
        return path.read_bytes()

    def put_if_absent(self, key: str, data: bytes) -> None:
        """Create the key with its full content, or raise FileExistsError. Readers never see a partial file."""
        _exclusive_key(key)
        path = self._stream_path(key)
        walk = self.root
        for segment in key.split("/")[:-1]:
            walk = walk / segment
            if walk.is_symlink():
                raise CommandError("storage path contains a symlink")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".put-", suffix=".tmp", delete=False) as staged:
            temporary = Path(staged.name)
            try:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
                try:
                    os.link(temporary, path)
                except OSError as exc:
                    if exc.errno in _NO_LINK:
                        raise CommandError(
                            "the local registry needs hard links (os.link); this filesystem does not support them"
                        ) from exc
                    raise
            finally:
                temporary.unlink(missing_ok=True)

    def stat(self, key: str) -> ObjectStat | None:
        path = self._stream_path(key)
        if not path.is_file():
            return None
        info = path.stat()
        return ObjectStat(key, info.st_size, _local_etag(info), info.st_mtime)

    def read_with_stat(self, key: str, limit: int) -> tuple[bytes, ObjectStat] | None:
        try:
            with self.open_object(key) as stream:
                before = os.fstat(stream.fileno())
                if before.st_size >= limit:
                    raise CommandError(f"object exceeds the {limit - 1} byte limit")
                data = stream.read(limit)
                after = os.fstat(stream.fileno())
        except (FileNotFoundError, IsADirectoryError):
            return None
        if len(data) != before.st_size or _local_etag(before) != _local_etag(after):
            raise CommandError("object changed while loading mesh")
        return data, ObjectStat(key, before.st_size, _local_etag(before), before.st_mtime)

    def read_limited(self, key: str, limit: int) -> bytes | None:
        try:
            with self.open_object(key) as stream:
                return stream.read(limit)
        except (FileNotFoundError, IsADirectoryError):
            return None

    def _folder(self, prefix: str) -> Path:
        return self._stream_path(prefix.rstrip("/")) if prefix.strip("/") else self.root

    def list_folder(self, prefix: str, limit: int, cursor: str) -> tuple[list[ObjectStat], list[str], str | None]:
        folder = self._folder(prefix)
        if not folder.is_dir():
            return [], [], None
        entries = {}
        for path in folder.iterdir():
            if path.is_symlink():
                continue
            key = prefix + path.name
            if path.is_dir():
                entries[key + "/"] = None
            elif path.is_file():
                info = path.stat()
                entries[key] = ObjectStat(key, info.st_size, _local_etag(info), info.st_mtime)
        keys = sorted(key for key in entries if key > cursor)
        page = keys[:limit]
        return ([entries[key] for key in page if entries[key] is not None],
                [key for key in page if entries[key] is None],
                page[-1] if len(keys) > limit else None)

    def iter_objects(self, prefix: str = ""):
        folder = self._folder(prefix.rpartition("/")[0])
        for path in folder.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            key = path.relative_to(self.root).as_posix()
            if key.startswith(prefix):
                info = path.stat()
                yield ObjectStat(key, info.st_size, _local_etag(info), info.st_mtime)

    def list_objects(self, prefix: str = "") -> list[ObjectStat]:
        root = self.root
        if not root.is_dir():
            return []
        found = []
        for path in root.rglob("*"):
            key = path.relative_to(root).as_posix()
            if prefix and not key.startswith(prefix):
                continue
            if path.is_symlink():
                self._stream_path(key)
            if not path.is_file():
                continue
            stat = path.stat()
            found.append(ObjectStat(key, stat.st_size, "", stat.st_mtime))
        found.sort(key=lambda item: item.key)
        return found

    def _stream_path(self, key: str) -> Path:
        validate_object_key(key, "local object key")
        path = self.root / key
        if self.root.resolve() not in path.resolve().parents:
            raise CommandError(f"object path escapes local store: {key!r}")
        return path

    def open_object(self, key: str):
        return self._stream_path(key).open("rb")

    def stat_object(self, key: str) -> ObjectStat:
        info = self._stream_path(key).stat()
        return ObjectStat(key, info.st_size, "", info.st_mtime)

    def write_object(self, key: str, stream, size: int, overwrite: bool) -> None:
        path = self._stream_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            staged = Path(temporary.name)
            try:
                shutil.copyfileobj(stream, temporary, length=8 * 1024 * 1024)
                temporary.close()
                if overwrite:
                    staged.replace(path)
                else:
                    os.link(staged, path)
            finally:
                staged.unlink(missing_ok=True)

    def delete(self, key: str) -> None:
        path = self._stream_path(key)
        if path.is_file() or path.is_symlink():
            path.unlink()


class S3Store:
    def __init__(self, bucket: str, client):
        self.bucket = bucket
        self.client = client

    @classmethod
    def from_env(cls) -> "S3Store":
        from materialize.config import load_storage_settings

        return cls.from_settings(load_storage_settings())

    @classmethod
    def from_settings(cls, settings) -> "S3Store":
        if not settings.bucket:
            raise CommandError("set S3_BUCKET")
        return cls(settings.bucket, build_s3_client(settings))

    def put(self, key: str, data: bytes) -> str:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data)
        return sha256_bytes(data)

    def get(self, key: str) -> bytes:
        data = self.read(key)
        if data is None:
            raise CommandError(f"missing object {key}")
        return data

    def read(self, key: str) -> bytes | None:
        try:
            with self.open_object(key) as body:
                return body.read()
        except FileNotFoundError:
            return None

    def open_object(self, key: str):
        return self._object_response(self.client.get_object, key)["Body"]

    def stat_object(self, key: str) -> ObjectStat:
        info = self._object_response(self.client.head_object, key)
        modified = info.get("LastModified", 0)
        if hasattr(modified, "timestamp"):
            modified = modified.timestamp()
        return ObjectStat(key, info["ContentLength"], info.get("ETag", ""), modified)

    def _object_response(self, operation, key: str):
        from botocore.exceptions import ClientError

        try:
            return operation(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
                raise FileNotFoundError(key) from exc
            raise

    def write_object(self, key: str, stream, size: int, overwrite: bool) -> None:
        target = {"Bucket": self.bucket, "Key": key}
        condition = {} if overwrite else {"IfNoneMatch": "*"}
        chunk_size = max(8 * 1024 * 1024, (size + 9999) // 10000)
        if size <= chunk_size:
            self.client.put_object(**target, Body=stream, ContentLength=size, **condition)
            return
        upload = self.client.create_multipart_upload(**target)
        target["UploadId"] = upload["UploadId"]
        parts = []
        try:
            for number, offset in enumerate(range(0, size, chunk_size), 1):
                response = self.client.upload_part(
                    **target, PartNumber=number, Body=stream.read(min(chunk_size, size - offset))
                )
                parts.append({"ETag": response["ETag"], "PartNumber": number})
            self.client.complete_multipart_upload(
                **target, MultipartUpload={"Parts": parts}, **condition
            )
        except Exception:
            self.client.abort_multipart_upload(**target)
            raise

    def put_if_absent(self, key: str, data: bytes) -> None:
        """Create the key with If-None-Match, or raise. Re-reads the key after writing. A backend that ignores the header can still lose a race between two writers; doctor and the first id issue probe this."""
        _exclusive_key(key)
        if self.read(key) is not None:
            raise FileExistsError(key)
        for attempt in range(CONFLICT_RETRIES):
            try:
                self.client.put_object(Bucket=self.bucket, Key=key, Body=data,
                                       ContentType="application/json", IfNoneMatch="*")
                break
            except Exception as exc:
                error = getattr(exc, "response", {}).get("Error", {}).get("Code")
                if error != "ConditionalRequestConflict" or attempt == CONFLICT_RETRIES - 1:
                    raise
                time.sleep(0.2 * (attempt + 1))
        if self.read(key) != data:
            raise CommandError(f"{key} does not hold the bytes just written; the backend may ignore If-None-Match")

    def stat(self, key: str) -> ObjectStat | None:
        try:
            return self.stat_object(key)
        except FileNotFoundError:
            return None

    def read_with_stat(self, key: str, limit: int) -> tuple[bytes, ObjectStat] | None:
        try:
            obj = self._object_response(self.client.get_object, key)
        except FileNotFoundError:
            return None
        body = obj["Body"]
        try:
            if obj["ContentLength"] >= limit:
                raise CommandError(f"object exceeds the {limit - 1} byte limit")
            return body.read(limit), ObjectStat(key, obj["ContentLength"], obj.get("ETag", ""),
                                                obj["LastModified"].timestamp())
        finally:
            body.close()

    def read_limited(self, key: str, limit: int) -> bytes | None:
        result = self.read_with_stat(key, limit)
        return result[0] if result else None

    def list_folder(self, prefix: str, limit: int, cursor: str) -> tuple[list[ObjectStat], list[str], str | None]:
        from botocore.exceptions import ClientError

        options = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/", "MaxKeys": limit}
        if cursor:
            options["ContinuationToken"] = cursor
        try:
            page = self.client.list_objects_v2(**options)
        except ClientError as exc:
            if cursor and exc.response.get("Error", {}).get("Code") in {"InvalidArgument", "InvalidToken"}:
                raise CommandError("invalid list cursor") from exc
            raise
        files = [ObjectStat(row["Key"], row["Size"], row.get("ETag", ""), row["LastModified"].timestamp())
                 for row in page.get("Contents", [])]
        dirs = [row["Prefix"] for row in page.get("CommonPrefixes", [])]
        return files, dirs, page.get("NextContinuationToken")

    def iter_objects(self, prefix: str = ""):
        token = None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            response = self.client.list_objects_v2(**kwargs)
            for item in response.get("Contents") or []:
                modified = item.get("LastModified", 0)
                if hasattr(modified, "timestamp"):
                    modified = modified.timestamp()
                yield ObjectStat(item["Key"], item["Size"], item.get("ETag", ""), float(modified))
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")

    def list_objects(self, prefix: str = "") -> list[ObjectStat]:
        return sorted(self.iter_objects(prefix), key=lambda item: item.key)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def presign_get(self, key: str, expires: int = 300) -> str:
        """Short-lived GET URL. The object stays private; the signature is the only credential."""
        return self.client.generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=int(expires),
        )


def build_s3_client(settings):
    """SigV4 client. A custom endpoint uses path-style addressing."""
    import boto3
    from botocore.config import Config

    region = settings.region or ("auto" if settings.backend == "r2" else "us-east-1")
    kwargs = {
        "region_name": region,
        "aws_access_key_id": settings.access_key or None,
        "aws_secret_access_key": settings.secret_key or None,
    }
    config = {"signature_version": "s3v4"}
    if settings.endpoint:
        kwargs["endpoint_url"] = settings.endpoint
        config["s3"] = {"addressing_style": "path"}
    kwargs["config"] = Config(**config)
    return boto3.client("s3", **kwargs)


class OverlayStore:
    """A store plus read-only local directories shown at key prefixes, for example
    local-bundles/<name>/. Writes and everything else go to the base store."""

    def __init__(self, base, mounts: dict[str, Path]):
        self.base = base
        self.mounts = {prefix.rstrip("/") + "/": LocalStore(Path(root)) for prefix, root in mounts.items()}

    def __getattr__(self, name):
        return getattr(self.base, name)

    def _mount(self, key: str):
        for prefix, store in self.mounts.items():
            if key.startswith(prefix):
                return store, prefix, key[len(prefix):]
        return None

    def _lift(self, stat: ObjectStat | None, prefix: str):
        return stat and ObjectStat(prefix + stat.key, stat.size, stat.etag, stat.modified)

    def stat(self, key: str):
        found = self._mount(key)
        return self._lift(found[0].stat(found[2]), found[1]) if found else self.base.stat(key)

    def read(self, key: str):
        found = self._mount(key)
        return found[0].read(found[2]) if found else self.base.read(key)

    def read_limited(self, key: str, limit: int):
        found = self._mount(key)
        return found[0].read_limited(found[2], limit) if found else self.base.read_limited(key, limit)

    def read_with_stat(self, key: str, limit: int):
        found = self._mount(key)
        if not found:
            return self.base.read_with_stat(key, limit)
        result = found[0].read_with_stat(found[2], limit)
        return result and (result[0], self._lift(result[1], found[1]))

    def list_folder(self, prefix: str, limit: int, cursor: str):
        found = self._mount(prefix)
        if found:
            files, dirs, more = found[0].list_folder(found[2], limit, cursor[len(found[1]):] if cursor else "")
            return ([self._lift(item, found[1]) for item in files], [found[1] + d for d in dirs],
                    found[1] + more if more else None)
        files, dirs, more = self.base.list_folder(prefix, limit, cursor)
        if not cursor:
            seen = set(dirs)
            for mount in self.mounts:
                if mount.startswith(prefix):
                    child = prefix + mount[len(prefix):].split("/", 1)[0] + "/"
                    if child not in seen:
                        seen.add(child)
                        dirs.append(child)
            dirs.sort()
        return files, dirs, more

    def iter_objects(self, prefix: str = ""):
        found = self._mount(prefix)
        if found:
            yield from (self._lift(item, found[1]) for item in found[0].iter_objects(found[2]))
            return
        yield from getattr(self.base, "iter_objects", self.base.list_objects)(prefix)

    def list_objects(self, prefix: str = "") -> list[ObjectStat]:
        return sorted(self.iter_objects(prefix), key=lambda item: item.key)


def store_from_settings(settings):
    if not settings.backend:
        return None
    if settings.backend == "local":
        return LocalStore(Path(settings.root or "data/store"))
    if settings.backend in {"s3", "r2"}:
        return S3Store.from_settings(settings)
    raise CommandError("storage backend must be local, s3, or r2")


def storage_from_env(start: Path | None = None):
    from materialize.config import load_storage_settings

    return store_from_settings(load_storage_settings(start))


def open_mode(mode: str, start: Path | None = None, required: bool = True):
    """Open the artifact store or the progress-history store."""
    from materialize.config import load_storage_settings

    if mode not in {"artifacts", "history"}:
        raise CommandError(f"unknown storage mode {mode}")
    settings = load_storage_settings(start).mode_settings(mode)
    if not settings.enabled:
        if required:
            raise CommandError(f"{mode} storage is turned off in materialize.toml")
        return None, settings
    store = store_from_settings(settings)
    if store is None:
        if required:
            raise CommandError("set MATERIALIZE_STORAGE to local, s3, or r2, or run materialize config storage")
        return None, settings
    return store, settings
