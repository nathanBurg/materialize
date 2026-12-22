"""Snapshot upload targets.

R2 keys are `<prefix>/<sha>/<path>`. A local export is `<dir>/<sha>/<path>`
so an agent without credentials can hand the directory to a later uploader.
Neither backend deletes an object. A key whose bytes differ is left in place.
"""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from materialize.errors import CommandError
from materialize.meta import sha256_bytes

METADATA_NAMES = ("files.json", "manifest.json", "manifest.sha256", "commit_meta.json")


class ObjectInfo:
    def __init__(self, size: int, sha256: str | None):
        self.size = int(size)
        self.sha256 = sha256


class LocalExport:
    """Write `<root>/<sha>/...`. `root` is the track export directory."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def label(self, sha: str, rel: str) -> str:
        return str(self._path(sha, rel))

    def head(self, sha: str, rel: str) -> ObjectInfo | None:
        path = self._path(sha, rel)
        if not path.is_file():
            return None
        data = path.read_bytes()
        return ObjectInfo(len(data), sha256_bytes(data))

    def get(self, sha: str, rel: str) -> bytes | None:
        path = self._path(sha, rel)
        if not path.is_file():
            return None
        return path.read_bytes()

    def put(self, sha: str, rel: str, data: bytes) -> None:
        if len(sha) != 40:
            raise CommandError("snapshot writes require a full 40-character sha")
        write_file(self._path(sha, rel), data)

    def list_rel(self, sha: str) -> dict[str, int]:
        folder = self._sha_dir(sha)
        if not folder.is_dir():
            return {}
        found = {}
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            try:
                found[path.relative_to(folder).as_posix()] = path.stat().st_size
            except FileNotFoundError:
                # Another writer may have just unlinked its temporary file.
                continue
        return found

    def _sha_dir(self, sha: str) -> Path:
        _check_sha(sha)
        return self.root / sha

    def _path(self, sha: str, rel: str) -> Path:
        _check_rel(rel)
        return self._sha_dir(sha).joinpath(*rel.split("/"))


class R2Export:
    """S3-compatible Cloudflare R2. Keys stay under `prefix`."""

    def __init__(self, client, bucket: str, prefix: str):
        self.client = client
        self.bucket = bucket
        self.prefix = clean_prefix(prefix)

    def label(self, sha: str, rel: str) -> str:
        return f"s3://{self.bucket}/{self.key(sha, rel)}"

    def key(self, sha: str, rel: str) -> str:
        _check_sha(sha)
        _check_rel(rel)
        return f"{self.prefix}/{sha}/{rel}"

    def head(self, sha: str, rel: str) -> ObjectInfo | None:
        from botocore.exceptions import ClientError

        key = self.key(sha, rel)
        try:
            response = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _is_missing(exc):
                return None
            raise
        metadata = response.get("Metadata") or {}
        return ObjectInfo(response["ContentLength"], metadata.get("sha256") or None)

    def get(self, sha: str, rel: str) -> bytes | None:
        return read_object(self.client, self.bucket, self.key(sha, rel))

    def put(self, sha: str, rel: str, data: bytes) -> None:
        if len(sha) != 40:
            raise CommandError("snapshot writes require a full 40-character sha")
        create_object(self.client, self.bucket, self.key(sha, rel), data)

    def list_rel(self, sha: str) -> dict[str, int]:
        _check_sha(sha)
        prefix = f"{self.prefix}/{sha}/"
        found = {}
        token = None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            response = self.client.list_objects_v2(**kwargs)
            for item in response.get("Contents") or []:
                key = item["Key"]
                if not key.startswith(prefix):
                    continue
                found[key[len(prefix) :]] = int(item["Size"])
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")
        return found


def write_file(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary:
            temporary.write(data)
        if overwrite:
            os.replace(temporary.name, path)
        else:
            try:
                os.link(temporary.name, path)
            except FileExistsError as exc:
                if path.read_bytes() != data:
                    raise CommandError(f"{path} already exists with different bytes; left in place") from exc
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def read_object(client, bucket: str, key: str) -> bytes | None:
    from botocore.exceptions import ClientError

    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if _is_missing(exc):
            return None
        raise
    return response["Body"].read()


def create_object(client, bucket: str, key: str, data: bytes) -> None:
    from botocore.exceptions import ClientError

    try:
        _upload(client, bucket, key, data)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        conflicts = {"409", "412", "PreconditionFailed", "ConditionalRequestConflict"}
        if code not in conflicts and status not in {409, 412}:
            raise
        if read_object(client, bucket, key) != data:
            raise CommandError(f"s3://{bucket}/{key} conflict: could not verify identical bytes") from exc


def _upload(client, bucket: str, key: str, data: bytes) -> None:
    metadata = {"sha256": sha256_bytes(data)}
    threshold = _multipart_threshold()
    if len(data) < threshold:
        client.put_object(Bucket=bucket, Key=key, Body=data, Metadata=metadata, IfNoneMatch="*")
        return
    upload = client.create_multipart_upload(Bucket=bucket, Key=key, Metadata=metadata)
    upload_id = upload["UploadId"]
    parts = []
    try:
        for number, start in enumerate(range(0, len(data), threshold), start=1):
            chunk = data[start : start + threshold]
            response = client.upload_part(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=number,
                Body=chunk,
            )
            parts.append({"ETag": response["ETag"], "PartNumber": number})
        client.complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
            IfNoneMatch="*",
        )
    except Exception:
        client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        raise


def r2_client():
    missing = [
        name
        for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
        if not os.environ.get(name)
    ]
    if missing:
        raise CommandError("set " + ", ".join(missing))
    import boto3
    from botocore.config import Config

    account = os.environ["R2_ACCOUNT_ID"]
    endpoint = os.environ.get("R2_ENDPOINT_URL") or f"https://{account}.r2.cloudflarestorage.com"
    # Real R2 wants region "auto". A stand-in endpoint (tests) uses us-east-1
    # unless R2_REGION says otherwise.
    if os.environ.get("R2_REGION"):
        region = os.environ["R2_REGION"]
    elif os.environ.get("R2_ENDPOINT_URL"):
        region = "us-east-1"
    else:
        region = "auto"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name=region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def r2_bucket() -> str:
    """Env wins. Otherwise use the bucket in materialize.toml."""
    bucket = os.environ.get("R2_BUCKET", "").strip()
    if bucket:
        return bucket
    from materialize.config import load_storage_settings

    configured = load_storage_settings().bucket.strip()
    if configured:
        return configured
    raise CommandError("set R2_BUCKET or storage.bucket in materialize.toml")


_MIN_MULTIPART = 5 * 1024 * 1024


def _multipart_threshold() -> int:
    """Part size for large uploads. S3 rejects every part but the last below 5 MiB."""
    raw = os.environ.get("MATERIALIZE_MULTIPART_THRESHOLD", str(8 * 1024 * 1024))
    try:
        value = int(raw)
    except ValueError as exc:
        raise CommandError("MATERIALIZE_MULTIPART_THRESHOLD must be an integer") from exc
    if value < _MIN_MULTIPART:
        raise CommandError(
            "MATERIALIZE_MULTIPART_THRESHOLD must be at least 5 MiB; "
            "smaller parts fail with EntityTooSmall"
        )
    return value


def clean_prefix(prefix: str) -> str:
    text = prefix.strip("/")
    if not text:
        raise CommandError("R2 prefix is empty")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CommandError(f"invalid R2 prefix {prefix!r}")
    return text


def _check_sha(sha: str) -> None:
    if len(sha) not in {7, 40}:
        raise CommandError(f"snapshot sha must be 7 or 40 hex characters, got {sha!r}")
    if any(char not in "0123456789abcdef" for char in sha):
        raise CommandError(f"snapshot sha is not hex: {sha!r}")


def _check_rel(rel: str) -> None:
    if not rel or rel.startswith("/") or "\\" in rel:
        raise CommandError(f"refusing object path {rel!r}")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CommandError(f"refusing object path {rel!r}")


def _is_missing(exc) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NotFound"} or status == 404
