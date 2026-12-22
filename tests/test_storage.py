import hashlib

import boto3
import pytest
from botocore.stub import Stubber

from materialize.errors import CommandError
from materialize.meta import sha256_bytes
from materialize.storage import LocalStore, S3Store, validate_object_key


@pytest.mark.parametrize("key", ["../escaped", "absolute", r"..\escaped", "symlink"])
def test_local_store_refuses_unsafe_keys(tmp_path, key):
    root = tmp_path / "store"
    root.mkdir()
    escaped = tmp_path / "escaped"
    escaped.write_bytes(b"outside")
    if key == "absolute":
        key = str(escaped)
    if key == "symlink":
        (root / key).symlink_to(escaped)

    store = LocalStore(root)
    for operation in (store.read, store.open_object, lambda key: store.put(key, b"changed")):
        with pytest.raises(CommandError):
            operation(key)
    assert escaped.read_bytes() == b"outside"
    assert sorted(path.name for path in root.iterdir()) == (["symlink"] if key == "symlink" else [])


def test_object_keys_reject_colon_in_any_segment(tmp_path):
    with pytest.raises(CommandError, match="invalid"):
        validate_object_key("safe/C:payload")
    store = LocalStore(tmp_path)
    with pytest.raises(CommandError, match="invalid"):
        store.put("safe/C:payload", b"nope")
    allowed = [
        "a.b.json",
        "v1..2",
        "cad/v1/fluorescence/模型.json",
        "cad/v1/fluorescence/profiles/orca/filament/Bambu PLA Basic @BBL X1C.json",
    ]
    for key in allowed:
        validate_object_key(key)
        store.put(key, b"ok")
        assert store.get(key) == b"ok"


def test_local_store_dedupes_by_hash(tmp_path):
    store = LocalStore(tmp_path)
    first = store.put("parts/aaa/clip/model.stl", b"same-bytes")
    second = store.put("parts/bbb/clip/model.stl", b"same-bytes")
    other = store.put("parts/aaa/clip/preview.png", b"other")
    assert first == second
    assert first != other
    left = tmp_path / "parts/aaa/clip/model.stl"
    right = tmp_path / "parts/bbb/clip/model.stl"
    assert left.stat().st_ino == right.stat().st_ino
    blob = tmp_path / "blobs" / first[:2] / first
    assert blob.read_bytes() == b"same-bytes"
    assert store.get("parts/aaa/clip/preview.png") == b"other"


def test_s3_store_writes_only_the_logical_key():
    data = b"same-bytes"
    digest = sha256_bytes(data)
    key = "parts/sha/clip/model.stl"
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
        endpoint_url="http://127.0.0.1:9",
    )
    stub = Stubber(client)
    for _ in range(2):
        stub.add_response("put_object", {}, {"Bucket": "bucket", "Key": key, "Body": data})
    stub.activate()
    store = S3Store("bucket", client)
    assert store.put(key, data) == digest
    assert store.put(key, data) == digest
    stub.assert_no_pending_responses()
    assert digest == hashlib.sha256(data).hexdigest()
