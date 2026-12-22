"""Check a configured storage backend.

The probe is one object: list, put, get, delete, then a SigV4 presigned GET
for S3 and R2. Local storage skips presigning. The JSON result names each
check and never includes credential values or the presigned URL.
"""

import uuid
from urllib.parse import parse_qs, urlparse

from materialize.config import StorageSettings, load_storage_settings, redact_credentials
from materialize.errors import CommandError


PROBE_BODY = b"materialize-doctor-probe\n"


def run_doctor(settings: StorageSettings | None = None) -> dict:
    settings = settings or load_storage_settings()
    result = _doctor_one(settings)
    extras = []
    for name in ("artifacts", "history"):
        mode = getattr(settings, name, None)
        if mode is None or not mode.explicit:
            continue
        selected = settings.mode_settings(name)
        if not selected.enabled:
            extras.append({"name": name, "ok": True, "skipped": True, "reason": f"{name} storage is off"})
            continue
        same = (
            selected.backend == settings.backend
            and selected.root == settings.root
            and selected.bucket == settings.bucket
            and selected.endpoint == settings.endpoint
        )
        if same:
            continue
        extra = _doctor_one(selected)
        for check in extra["checks"]:
            extras.append({**check, "name": f"{name}.{check['name']}"})
    if extras:
        result["checks"] = [*result["checks"], *extras]
        result["ok"] = all(item.get("ok") for item in result["checks"])
    return result


def _doctor_one(settings: StorageSettings | None = None) -> dict:
    settings = settings or load_storage_settings()
    public = settings.public()
    checks: list[dict] = []
    if not settings.backend:
        checks.append({"name": "config", "ok": False, "error": "no storage backend is configured"})
        return _result(public, checks)
    if settings.backend == "local":
        checks.append(
            {
                "name": "credentials",
                "ok": True,
                "skipped": True,
                "reason": "local backend stores files on disk",
            }
        )
        checks.extend(_local_checks(settings))
        return _result(public, checks)
    checks.append(_credential_check(settings))
    if not checks[-1]["ok"]:
        return _result(public, checks)
    try:
        from materialize.storage import build_s3_client

        client = build_s3_client(settings)
    except CommandError as exc:
        checks.append({"name": "bucket", "ok": False, "error": redact_credentials(str(exc))})
        return _result(public, checks)
    except Exception as exc:
        checks.append({"name": "bucket", "ok": False, "error": _safe_error(exc)})
        return _result(public, checks)
    checks.extend(_remote_checks(client, settings))
    return _result(public, checks)


def sigv4_parts(url: str) -> dict:
    """Return the SigV4 query fields, or an error when the URL is not SigV4."""
    query = parse_qs(urlparse(url).query)
    sigv2 = query.get("AWSAccessKeyId") or (query.get("Signature") and "X-Amz-Algorithm" not in query)
    if sigv2:
        raise CommandError("presigned URL is SigV2; S3 and R2 require SigV4")
    algorithm = (query.get("X-Amz-Algorithm") or [""])[0]
    signature = (query.get("X-Amz-Signature") or [""])[0]
    credential = (query.get("X-Amz-Credential") or [""])[0]
    if algorithm != "AWS4-HMAC-SHA256" or not signature or not credential:
        raise CommandError("presigned URL is not SigV4")
    return {"algorithm": algorithm, "signed": True}


def _local_checks(settings: StorageSettings) -> list[dict]:
    from materialize.storage import LocalStore

    checks = []
    root_check = {"name": "bucket", "ok": True, "root": settings.root}
    try:
        store = LocalStore(settings.root)
        store.root.mkdir(parents=True, exist_ok=True)
        probe = store.root / ".materialize-doctor-write"
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as exc:
        root_check["ok"] = False
        root_check["error"] = str(exc)
        checks.append(root_check)
        return checks
    checks.append(root_check)
    key = f"materialize-doctor/probe-{uuid.uuid4().hex}"
    try:
        store.put(key, PROBE_BODY)
        checks.append({"name": "put", "ok": True, "key": key})
    except Exception as exc:
        checks.append({"name": "put", "ok": False, "error": _safe_error(exc)})
        return checks
    try:
        listed = [item.key for item in store.list_objects("materialize-doctor/")]
        if key not in listed:
            raise CommandError("probe key missing from list")
        checks.append({"name": "list", "ok": True})
    except Exception as exc:
        checks.append({"name": "list", "ok": False, "error": _safe_error(exc)})
    try:
        body = store.get(key)
        if body != PROBE_BODY:
            raise CommandError("probe body does not match")
        checks.append({"name": "get", "ok": True, "bytes": len(body)})
    except Exception as exc:
        checks.append({"name": "get", "ok": False, "error": _safe_error(exc)})
    checks.append(
        {
            "name": "sigv4",
            "ok": True,
            "skipped": True,
            "reason": "local backend has no presigned URLs",
        }
    )
    try:
        store.delete(key)
        if store.read(key) is not None:
            raise CommandError("probe key still present after delete")
        checks.append({"name": "delete", "ok": True})
    except Exception as exc:
        checks.append({"name": "delete", "ok": False, "error": _safe_error(exc)})
    return checks


def _remote_checks(client, settings: StorageSettings) -> list[dict]:
    checks = []
    try:
        client.head_bucket(Bucket=settings.bucket)
        checks.append({"name": "bucket", "ok": True, "bucket": settings.bucket})
    except Exception as exc:
        checks.append({"name": "bucket", "ok": False, "error": _safe_error(exc)})
        return checks
    key = f"materialize-doctor/probe-{uuid.uuid4().hex}"
    try:
        client.put_object(Bucket=settings.bucket, Key=key, Body=PROBE_BODY)
        checks.append({"name": "put", "ok": True, "key": key})
    except Exception as exc:
        checks.append({"name": "put", "ok": False, "error": _safe_error(exc)})
        return checks
    checks.append(_conditional_put_check(client, settings.bucket, key))
    try:
        found = _list_keys(client, settings.bucket, key)
        if key not in found:
            raise CommandError("probe key missing from list")
        checks.append({"name": "list", "ok": True})
    except Exception as exc:
        checks.append({"name": "list", "ok": False, "error": _safe_error(exc)})
    try:
        body = client.get_object(Bucket=settings.bucket, Key=key)["Body"].read()
        if body != PROBE_BODY:
            raise CommandError("probe body does not match")
        checks.append({"name": "get", "ok": True, "bytes": len(body)})
    except Exception as exc:
        checks.append({"name": "get", "ok": False, "error": _safe_error(exc)})
    try:
        url = client.generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": settings.bucket, "Key": key},
            ExpiresIn=60,
        )
        parts = sigv4_parts(url)
        checks.append({"name": "sigv4", "ok": True, "algorithm": parts["algorithm"]})
    except Exception as exc:
        checks.append({"name": "sigv4", "ok": False, "error": _safe_error(exc)})
    try:
        client.delete_object(Bucket=settings.bucket, Key=key)
        left = _list_keys(client, settings.bucket, key)
        if key in left:
            raise CommandError("probe key still present after delete")
        checks.append({"name": "delete", "ok": True})
    except Exception as exc:
        checks.append({"name": "delete", "ok": False, "error": _safe_error(exc)})
    return checks


def _conditional_put_check(client, bucket: str, key: str) -> dict:
    """The part ID registry needs a create-only write. A second write must be refused."""
    try:
        client.put_object(Bucket=bucket, Key=key, Body=PROBE_BODY, IfNoneMatch="*")
    except Exception as exc:
        code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or "")
        if code in {"PreconditionFailed", "412"}:
            return {"name": "conditional_put", "ok": True}
        return {"name": "conditional_put", "ok": False, "error": _safe_error(exc)}
    return {"name": "conditional_put", "ok": False, "error": "backend ignores If-None-Match; registry writes are not safe"}


def _credential_check(settings: StorageSettings) -> dict:
    missing = []
    if not settings.access_key:
        missing.append("S3_ACCESS_KEY_ID or R2_ACCESS_KEY_ID")
    if not settings.secret_key:
        missing.append("S3_SECRET_ACCESS_KEY or R2_SECRET_ACCESS_KEY")
    if not settings.bucket:
        missing.append("bucket")
    if settings.backend == "r2" and not settings.endpoint:
        missing.append("R2 account id or endpoint")
    if missing:
        return {"name": "credentials", "ok": False, "error": "missing " + ", ".join(missing)}
    return {"name": "credentials", "ok": True}


def _list_keys(client, bucket: str, prefix: str) -> list[str]:
    keys = []
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        response = client.list_objects_v2(**kwargs)
        for item in response.get("Contents") or []:
            keys.append(item["Key"])
        if not response.get("IsTruncated"):
            return keys
        token = response.get("NextContinuationToken")


def _result(public: dict, checks: list[dict]) -> dict:
    ok = all(item.get("ok") for item in checks)
    return {"ok": ok, "storage": public, "checks": checks}


def _safe_error(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error") or {}
        code = str(err.get("Code") or "")
        message = str(err.get("Message") or "")
        text = " ".join(part for part in (code, message) if part)
        if text:
            return redact_credentials(text)
    if isinstance(exc, CommandError):
        return redact_credentials(str(exc))
    return exc.__class__.__name__
