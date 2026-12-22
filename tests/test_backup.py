"""Verified backup against local files and an in-memory S3 client."""

import hashlib
import io
import json

import pytest
from botocore.exceptions import ClientError

from materialize.backup import backup, verify
from materialize.cli import main
from materialize.errors import CommandError
from materialize.storage import LocalStore, S3Store


class FakeS3:
    def __init__(self, page_size=1000):
        self.objects = {}
        self.metadata = {}
        self.page_size = page_size
        self.reads = []
        self.writes = []
        self.uploads = {}

    @staticmethod
    def _error(code, operation):
        return ClientError({"Error": {"Code": code}}, operation)

    def put_object(self, *, Bucket, Key, Body, Metadata=None, IfNoneMatch=None, ContentLength=None):
        target = Bucket, Key
        if IfNoneMatch == "*" and target in self.objects:
            raise self._error("PreconditionFailed", "PutObject")
        data = Body.read() if hasattr(Body, "read") else Body
        if ContentLength is not None:
            assert len(data) == ContentLength
        self.objects[target] = data
        self.metadata[target] = Metadata or {}
        self.writes.append(target)
        return {"ETag": '"fixed"'}

    def head_object(self, *, Bucket, Key):
        target = Bucket, Key
        if target not in self.objects:
            raise self._error("404", "HeadObject")
        return {
            "ContentLength": len(self.objects[target]),
            "ETag": '"fixed"',
            "Metadata": self.metadata.get(target, {}),
        }

    def get_object(self, *, Bucket, Key):
        info = self.head_object(Bucket=Bucket, Key=Key)
        self.reads.append((Bucket, Key))
        return {**info, "Body": io.BytesIO(self.objects[Bucket, Key])}

    def list_objects_v2(self, *, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(key for bucket, key in self.objects if bucket == Bucket and key.startswith(Prefix))
        start = int(ContinuationToken or 0)
        end = start + self.page_size
        return {
            "IsTruncated": end < len(keys),
            "NextContinuationToken": str(end),
            "Contents": [
                {"Key": key, "Size": len(self.objects[Bucket, key]), "ETag": '"fixed"'}
                for key in keys[start:end]
            ],
        }

    def create_multipart_upload(self, *, Bucket, Key):
        upload_id = str(len(self.uploads))
        self.uploads[upload_id] = {}
        return {"UploadId": upload_id}

    def upload_part(self, *, Bucket, Key, UploadId, PartNumber, Body):
        self.uploads[UploadId][PartNumber] = Body
        return {"ETag": '"part"'}

    def complete_multipart_upload(self, *, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch=None):
        data = b"".join(self.uploads[UploadId][part["PartNumber"]] for part in MultipartUpload["Parts"])
        return self.put_object(Bucket=Bucket, Key=Key, Body=data, IfNoneMatch=IfNoneMatch)

    def delete_object(self, **kwargs):
        pytest.fail("backup called delete_object")

    def delete_objects(self, **kwargs):
        pytest.fail("backup called delete_objects")


@pytest.fixture
def reports(tmp_path):
    return {
        "manifest": tmp_path / "backup.manifest.jsonl",
        "summary": tmp_path / "backup.summary.json",
    }


def test_local_backup_empty_and_multiple_chunks(tmp_path, reports):
    src, dst = LocalStore(tmp_path / "src"), LocalStore(tmp_path / "dst")
    objects = {"empty": b"", "nested/long": b"abcdefghij", "small": b"hi"}
    for key, content in objects.items():
        src.put(f"source/{key}", content)
    outcome = backup(src, dst, src_prefix="source", dst_prefix="archive", chunk_size=3, **reports)
    assert outcome["ok"] and outcome["verified"] == outcome["copied"] == 3
    assert outcome["total_bytes"] == 12
    assert json.loads(reports["summary"].read_text()) == outcome
    for line in reports["manifest"].read_text().splitlines():
        row = json.loads(line)
        assert row["verified"] and row["verified_at"]
        content = objects[row["key"]]
        assert row["sha256"] == hashlib.sha256(content).hexdigest()
        assert row["size"] == len(content)
        assert dst.get(f"archive/{row['key']}") == content
    assert verify(src, dst, src_prefix="source", dst_prefix="archive", chunk_size=3, **reports)["ok"]


def test_resume_skips_and_recopies_missing_destination(reports):
    client = FakeS3(page_size=1)
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("keep", b"kept")
    src.put("lost", b"restore")
    assert backup(src, dst, **reports)["ok"]
    before = reports["manifest"].read_text()
    client.reads.clear()
    client.writes.clear()
    client.objects.pop(("dst", "lost"))
    outcome = backup(src, dst, **reports)
    assert outcome["ok"] and outcome["skipped"] == outcome["copied"] == 1
    assert client.writes == [("dst", "lost")]
    assert sorted(client.reads) == [("dst", "keep"), ("dst", "lost"), ("src", "lost")]
    assert reports["manifest"].read_text().startswith(before)
    assert len(reports["manifest"].read_text().splitlines()) == 3


def test_resume_rejects_same_size_corruption(reports):
    pytest.importorskip("moto")
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client(
            "s3", region_name="us-east-1",
            aws_access_key_id="test", aws_secret_access_key="test",
        )
        for bucket in ("backup-source", "backup-destination"):
            client.create_bucket(Bucket=bucket)
        src = S3Store("backup-source", client)
        dst = S3Store("backup-destination", client)
        src.put("good.txt", b"abc")
        src.put("corrupt.txt", b"abc")
        assert backup(src, dst, **reports)["ok"]
        dst.put("corrupt.txt", b"abz")

        outcome = backup(src, dst, **reports)
        assert not outcome["ok"]
        assert outcome["skipped"] == 1 and outcome["copied"] == 0
        assert [item["key"] for item in outcome["mismatches"]] == ["corrupt.txt"]
        assert dst.get("corrupt.txt") == b"abz"
        assert backup(src, dst, overwrite=True, **reports)["ok"]
        assert dst.get("corrupt.txt") == b"abc"


def test_recheck_reports_key_missing_from_both_stores(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("included/a.txt", b"abc")
    assert backup(src, dst, src_prefix="included", **reports)["ok"]
    client.objects.clear()
    assert backup(src, dst, src_prefix="other", recheck=True, **reports)["ok"]
    assert backup(src, dst, src_prefix="included", **reports)["ok"]

    outcome = backup(src, dst, src_prefix="included", recheck=True, **reports)
    assert not outcome["ok"]
    assert [item["key"] for item in outcome["missing"]] == ["a.txt"]


def test_recheck_reports_key_missing_from_source_only(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("included/a.txt", b"abc")
    assert backup(src, dst, src_prefix="included", **reports)["ok"]
    client.objects.pop(("src", "included/a.txt"))
    outcome = backup(src, dst, src_prefix="included", recheck=True, **reports)
    assert not outcome["ok"]
    assert [item["key"] for item in outcome["missing"]] == ["a.txt"]
    assert outcome["missing"][0]["error"] == "source object is missing"
    assert dst.get("a.txt") == b"abc"


def test_read_errors_are_redacted_in_reports(tmp_path, reports):
    class UnreadableStore(LocalStore):
        def open_object(self, key):
            raise RuntimeError("could not read https://user:s3cret@example.com/obj")

    src = UnreadableStore(tmp_path / "src")
    dst = LocalStore(tmp_path / "dst")
    src.put("included/a.txt", b"abc")
    outcome = backup(src, dst, src_prefix="included", **reports)
    assert not outcome["ok"]
    assert outcome["failed"][0]["error"] == "could not read https://[REDACTED]@example.com/obj"
    assert json.loads(reports["manifest"].read_text())["error"] == outcome["failed"][0]["error"]
    assert "s3cret" not in reports["manifest"].read_text()
    assert "s3cret" not in reports["summary"].read_text()
    assert json.loads(reports["summary"].read_text())["failed"] == outcome["failed"]


def test_dry_run_lists_only(reports):
    client = FakeS3(page_size=1)
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("included/one", b"abc")
    src.put("excluded/two", b"1234")
    assert backup(src, dst, src_prefix="included", **reports)["ok"]
    src.put("included/two", b"defg")
    client.reads.clear()
    client.writes.clear()
    before = {path: path.read_bytes() for path in reports.values()}
    outcome = backup(src, dst, src_prefix="included", dry_run=True, **reports)
    assert (outcome["object_count"], outcome["total_bytes"], outcome["already_verified"]) == (2, 7, 1)
    assert not client.reads and not client.writes
    assert all(path.read_bytes() == data for path, data in before.items())


def test_same_bucket_overlap_rejected_without_io(reports):
    client = FakeS3()
    src, dst = S3Store("bucket", client), S3Store("bucket", client)
    with pytest.raises(CommandError, match="overlapping prefixes"):
        backup(src, dst, src_prefix="parts", dst_prefix="parts/archive", **reports)
    with pytest.raises(CommandError, match="overlapping prefixes"):
        backup(src, dst, src_prefix="parts/archive", dst_prefix="parts", **reports)
    assert backup(src, dst, src_prefix="parts", dst_prefix="parts-old", **reports)["ok"]


def test_verify_hashes_both_sides_with_identical_etags_and_sizes(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("original", b"abc")
    src.put("corrupt", b"abc")
    src.put("missing", b"bye")
    assert backup(src, dst, **reports)["ok"]
    client.objects["src", "original"] = b"abz"
    client.objects["dst", "corrupt"] = b"abz"
    client.objects.pop(("dst", "missing"))
    outcome = verify(src, dst, **reports)
    assert not outcome["ok"]
    assert [(item["key"], item["error"].split(":")[0]) for item in outcome["mismatches"]] == [
        ("corrupt", "destination"), ("original", "source"),
    ]
    assert [item["key"] for item in outcome["missing"]] == ["missing"]


def test_verify_reports_new_source_keys(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("first", b"yes")
    assert backup(src, dst, **reports)["ok"]
    src.put("new", b"new")
    outcome = verify(src, dst, **reports)
    assert not outcome["ok"] and outcome["unbacked"] == ["new"]
    assert verify(src, dst, allow_new=True, **reports)["ok"]


def test_overwrite_requires_opt_in_and_recheck_reads_equal_sizes(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    src.put("match", b"one")
    src.put("other", b"new")
    dst.put("match", b"one")
    dst.put("other", b"old")
    outcome = backup(src, dst, **reports)
    assert not outcome["ok"] and outcome["verified"] == 1
    assert [item["key"] for item in outcome["mismatches"]] == ["other"]
    assert dst.get("other") == b"old"
    assert backup(src, dst, overwrite=True, **reports)["ok"]
    src.put("other", b"new".upper())
    assert backup(src, dst, **reports)["skipped"] == 2
    assert not backup(src, dst, recheck=True, **reports)["ok"]
    assert dst.get("other") == b"new"


def test_s3_backup_uses_conditional_multipart(reports):
    client = FakeS3()
    src, dst = S3Store("src", client), S3Store("dst", client)
    data = b"a" * (8 * 1024 * 1024) + b"b"
    src.put("large", data)
    assert backup(src, dst, **reports)["ok"]
    assert dst.get("large") == data
    assert [len(part) for part in client.uploads["0"].values()] == [8 * 1024 * 1024, 1]


def test_backup_cli_credentials_and_verify_exit_status(monkeypatch, capsys, reports):
    client = FakeS3()
    captured = {}

    def build(settings):
        captured[settings.bucket] = (settings.access_key, settings.secret_key, settings.endpoint)
        return client

    monkeypatch.setattr("materialize.storage.build_s3_client", build)
    monkeypatch.setenv("R2_ACCOUNT_ID", "source")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "src-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "src-secret")
    monkeypatch.setenv("MATERIALIZE_STORAGE", "r2")
    monkeypatch.setenv("MATERIALIZE_BACKUP_ACCOUNT_ID", "destination")
    monkeypatch.setenv("MATERIALIZE_BACKUP_ACCESS_KEY_ID", "dst-key")
    monkeypatch.setenv("MATERIALIZE_BACKUP_SECRET_ACCESS_KEY", "dst-secret")
    client.put_object(Bucket="src", Key="one", Body=b"one")
    args = [
        "--src-bucket", "src", "--dst-bucket", "dst",
        "--manifest", str(reports["manifest"]), "--summary", str(reports["summary"]),
    ]
    assert main(["store", "backup", *args]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert captured["src"] == ("src-key", "src-secret", "https://source.r2.cloudflarestorage.com")
    assert captured["dst"] == ("dst-key", "dst-secret", "https://destination.r2.cloudflarestorage.com")
    client.objects["dst", "one"] = b"two"
    assert main(["store", "verify", *args]) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


def test_backup_reports_corrupt_and_unreadable_objects_and_continues(reports):
    class FailingClient(FakeS3):
        def get_object(self, *, Bucket, Key):
            if (Bucket, Key) == ("src", "blocked"):
                raise self._error("AccessDenied", "GetObject")
            return super().get_object(Bucket=Bucket, Key=Key)

        def put_object(self, *, Bucket, Key, Body, **kwargs):
            result = super().put_object(Bucket=Bucket, Key=Key, Body=Body, **kwargs)
            if (Bucket, Key) == ("dst", "corrupt"):
                self.objects[Bucket, Key] = b"bad"
            return result

    client = FailingClient()
    src, dst = S3Store("src", client), S3Store("dst", client)
    for key in ("blocked", "corrupt", "good"):
        src.put(key, b"yes")
    result = backup(src, dst, **reports)
    assert not result["ok"] and result["verified"] == 1
    assert [item["key"] for item in result["failed"]] == ["blocked"]
    assert [item["key"] for item in result["mismatches"]] == ["corrupt"]
    assert dst.get("good") == b"yes"
    assert len(reports["manifest"].read_text().splitlines()) == 3
