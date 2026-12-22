"""labb-storage, through boto3 as apps use it (a real server on a port), and through labb's API."""

import base64
import hashlib
import io
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import boto3
import httpx
import pytest
import uvicorn
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from labb_storage import app as service
from labb_storage import sigv4
from labb_storage.store import Store

TOKEN = {"Authorization": "Bearer t"}
admin = TestClient(service.app)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def endpoint():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "store", Store(tmp_path))
    monkeypatch.setattr(service, "TOKEN", "t")
    return service.store


def make_bucket(name="app-1", **settings) -> dict:
    response = admin.put(f"/_labb/buckets/{name}", headers=TOKEN, json=settings)
    assert response.status_code == 200, response.text
    return admin.post(f"/_labb/buckets/{name}/keys", headers=TOKEN).json()


def s3_client(endpoint, key: dict, **config):
    return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key["access_key_id"],
                        aws_secret_access_key=key["secret_access_key"], region_name="us-east-1",
                        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}, **config))


@pytest.fixture
def s3(endpoint):
    return s3_client(endpoint, make_bucket())


def code(error: ClientError) -> str:
    return error.response["Error"]["Code"]


def test_objects_and_their_history(s3):
    first = s3.put_object(Bucket="app-1", Key="notes/a.txt", Body=b"one", ContentType="text/plain", Metadata={"by": "me"})
    second = s3.put_object(Bucket="app-1", Key="notes/a.txt", Body=b"two")
    assert first["VersionId"] != second["VersionId"]
    assert first["ETag"] == f'"{hashlib.md5(b"one").hexdigest()}"'

    got = s3.get_object(Bucket="app-1", Key="notes/a.txt")
    assert got["Body"].read() == b"two" and got["VersionId"] == second["VersionId"]
    old = s3.get_object(Bucket="app-1", Key="notes/a.txt", VersionId=first["VersionId"])
    assert old["Body"].read() == b"one" and old["ContentType"] == "text/plain" and old["Metadata"] == {"by": "me"}
    assert s3.head_object(Bucket="app-1", Key="notes/a.txt")["ContentLength"] == 3
    assert s3.get_object(Bucket="app-1", Key="notes/a.txt", Range="bytes=1-")["Body"].read() == b"wo"

    # Deleting leaves a marker on top; the history stays
    deleted = s3.delete_object(Bucket="app-1", Key="notes/a.txt")
    assert deleted["DeleteMarker"] is True
    with pytest.raises(ClientError) as e:
        s3.get_object(Bucket="app-1", Key="notes/a.txt")
    assert code(e.value) == "NoSuchKey"
    versions = s3.list_object_versions(Bucket="app-1", Prefix="notes/")
    assert [v["VersionId"] for v in versions["Versions"]] == [second["VersionId"], first["VersionId"]]
    assert versions["DeleteMarkers"][0]["IsLatest"] is True

    # An old version back, the S3 way: copied onto its own key
    s3.copy_object(Bucket="app-1", Key="notes/a.txt", CopySource={"Bucket": "app-1", "Key": "notes/a.txt", "VersionId": first["VersionId"]})
    assert s3.get_object(Bucket="app-1", Key="notes/a.txt")["Body"].read() == b"one"
    # Removing the newest version for good makes the one before it the newest
    newest = s3.head_object(Bucket="app-1", Key="notes/a.txt")["VersionId"]
    s3.delete_object(Bucket="app-1", Key="notes/a.txt", VersionId=newest)
    with pytest.raises(ClientError):
        s3.get_object(Bucket="app-1", Key="notes/a.txt")
    s3.delete_object(Bucket="app-1", Key="notes/a.txt", VersionId=deleted["VersionId"])
    assert s3.get_object(Bucket="app-1", Key="notes/a.txt")["Body"].read() == b"two"
    assert s3.get_bucket_versioning(Bucket="app-1")["Status"] == "Enabled"


def test_listing_folders_pages_and_odd_names(s3):
    names = ["a b+c.txt", "dir/x.txt", "dir/y.txt", "dir/sub/z.txt", "zé.txt"] + [f"many/{i:03d}" for i in range(25)]
    for name in names:
        s3.put_object(Bucket="app-1", Key=name, Body=name.encode())
    top = s3.list_objects_v2(Bucket="app-1", Delimiter="/")
    assert [c["Key"] for c in top["Contents"]] == ["a b+c.txt", "zé.txt"]
    assert [p["Prefix"] for p in top["CommonPrefixes"]] == ["dir/", "many/"]
    inside = s3.list_objects_v2(Bucket="app-1", Prefix="dir/", Delimiter="/")
    assert [c["Key"] for c in inside["Contents"]] == ["dir/x.txt", "dir/y.txt"]
    assert [p["Prefix"] for p in inside["CommonPrefixes"]] == ["dir/sub/"]
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket="app-1", PaginationConfig={"PageSize": 7})
    assert [c["Key"] for page in pages for c in page.get("Contents", [])] == sorted(names)
    pages = s3.get_paginator("list_objects").paginate(Bucket="app-1", Prefix="many/", PaginationConfig={"PageSize": 10})
    assert len([c for page in pages for c in page["Contents"]]) == 25
    versions = s3.get_paginator("list_object_versions").paginate(Bucket="app-1", PaginationConfig={"PageSize": 4})
    assert len([v for page in versions for v in page.get("Versions", [])]) == len(names)


def test_multipart_upload(s3):
    data = bytes(range(256)) * (11 * 4096)  # 11 MB
    s3.upload_fileobj(io.BytesIO(data), "app-1", "big.bin",
                      Config=TransferConfig(multipart_threshold=5 * 1024 * 1024, multipart_chunksize=5 * 1024 * 1024))
    head = s3.head_object(Bucket="app-1", Key="big.bin")
    assert head["ContentLength"] == len(data) and head["ETag"].endswith('-3"')
    out = io.BytesIO()
    s3.download_fileobj("app-1", "big.bin", out)
    assert out.getvalue() == data
    upload = s3.create_multipart_upload(Bucket="app-1", Key="gone.bin")["UploadId"]
    s3.upload_part(Bucket="app-1", Key="gone.bin", UploadId=upload, PartNumber=1, Body=b"x")
    assert s3.list_parts(Bucket="app-1", Key="gone.bin", UploadId=upload)["Parts"][0]["Size"] == 1
    s3.abort_multipart_upload(Bucket="app-1", Key="gone.bin", UploadId=upload)
    with pytest.raises(ClientError) as e:
        s3.complete_multipart_upload(Bucket="app-1", Key="gone.bin", UploadId=upload, MultipartUpload={"Parts": []})
    assert code(e.value) == "NoSuchUpload"


def test_delete_objects_and_conditions(s3):
    for name in ("a", "b"):
        s3.put_object(Bucket="app-1", Key=name, Body=b"1")
    done = s3.delete_objects(Bucket="app-1", Delete={"Objects": [{"Key": "a"}, {"Key": "b"}]})
    assert sorted(d["Key"] for d in done["Deleted"]) == ["a", "b"]
    assert s3.list_objects_v2(Bucket="app-1")["KeyCount"] == 0
    s3.put_object(Bucket="app-1", Key="once", Body=b"1", IfNoneMatch="*")
    with pytest.raises(ClientError) as e:
        s3.put_object(Bucket="app-1", Key="once", Body=b"2", IfNoneMatch="*")
    assert code(e.value) == "PreconditionFailed"


def test_presigned_urls(s3):
    s3.put_object(Bucket="app-1", Key="report.txt", Body=b"hello")
    url = s3.generate_presigned_url("get_object", Params={"Bucket": "app-1", "Key": "report.txt",
                                                          "ResponseContentDisposition": "attachment"}, ExpiresIn=60)
    response = httpx.get(url)
    assert response.content == b"hello" and response.headers["content-disposition"] == "attachment"
    assert httpx.get(url.replace("report.txt", "other.txt")).status_code == 403
    put = s3.generate_presigned_url("put_object", Params={"Bucket": "app-1", "Key": "up.txt"}, ExpiresIn=60)
    assert httpx.put(put, content=b"sent").status_code == 200
    assert s3.get_object(Bucket="app-1", Key="up.txt")["Body"].read() == b"sent"


def test_a_key_opens_its_own_bucket_only(endpoint, s3):
    other = make_bucket("app-2")
    with pytest.raises(ClientError) as e:
        s3.put_object(Bucket="app-2", Key="x", Body=b"1")
    assert code(e.value) == "AccessDenied"
    assert [b["Name"] for b in s3.list_buckets()["Buckets"]] == ["app-1"]
    wrong = s3_client(endpoint, {**other, "secret_access_key": "nope"})
    with pytest.raises(ClientError) as e:
        wrong.list_objects_v2(Bucket="app-2")
    assert code(e.value) == "SignatureDoesNotMatch"
    # A new key, and the old one stops working
    newer = admin.post("/_labb/buckets/app-2/keys", headers=TOKEN).json()
    with pytest.raises(ClientError) as e:
        s3_client(endpoint, other).list_objects_v2(Bucket="app-2")
    assert code(e.value) == "InvalidAccessKeyId"
    assert s3_client(endpoint, newer).list_objects_v2(Bucket="app-2")["KeyCount"] == 0
    assert httpx.get(f"{endpoint}/app-1/x").status_code == 403


def test_checksums_boto3_sends(endpoint):
    key = make_bucket()
    s3 = s3_client(endpoint, key, request_checksum_calculation="when_supported")
    s3.put_object(Bucket="app-1", Key="c", Body=b"checked", ChecksumAlgorithm="CRC32")
    s3.put_object(Bucket="app-1", Key="s", Body=b"checked", ChecksumAlgorithm="SHA256")
    assert s3.get_object(Bucket="app-1", Key="c")["Body"].read() == b"checked"


def signed_headers(key: dict, method: str, path: str, headers: dict, payload: str) -> dict:
    """What a client signing by hand sends"""
    now = datetime.now(UTC)
    amz_date, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {**headers, "x-amz-date": amz_date, "x-amz-content-sha256": payload}
    names = sorted(["host", *headers])
    lines = "".join(f"{n}:{headers[n] if n != 'host' else headers.get('host', 'testserver')}\n" for n in names)
    request = "\n".join([method, path, "", lines, ";".join(names), payload])
    scope = f"{date}/us-east-1/s3/aws4_request"
    signing = sigv4.signing_key(key["secret_access_key"], date, "us-east-1", "s3")
    signature = sigv4._signature(signing, amz_date, scope, request)
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={key['access_key_id']}/{scope}, "
                                f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return headers, sigv4.Auth(key["access_key_id"], "app-1", signature, scope, amz_date, signing, payload)


def test_signed_aws_chunked_bodies():
    key = make_bucket()
    pieces = [b"a" * 70000, b"b" * 10]
    headers, auth = signed_headers(key, "PUT", "/app-1/chunked", {
        "content-encoding": "aws-chunked", "x-amz-decoded-content-length": str(sum(map(len, pieces)))},
        "STREAMING-AWS4-HMAC-SHA256-PAYLOAD")
    body, previous = b"", auth.signature
    for piece in [*pieces, b""]:
        signature = auth.chunk_signature(previous, piece)
        body += f"{len(piece):x};chunk-signature={signature}\r\n".encode() + piece + b"\r\n"
        previous = signature
    assert admin.put("/app-1/chunked", content=body, headers=headers).status_code == 200
    assert service.store.get("app-1", "chunked")["size"] == 70010
    assert "content-encoding" not in service.store.get("app-1", "chunked")["meta"]
    # A piece changed on the way fails
    headers, auth = signed_headers(key, "PUT", "/app-1/bad", {"x-amz-decoded-content-length": "3"}, "STREAMING-AWS4-HMAC-SHA256-PAYLOAD")
    body = f"3;chunk-signature={auth.chunk_signature(auth.signature, b'abc')}\r\nabd\r\n".encode()
    assert admin.put("/app-1/bad", content=body, headers=headers).status_code == 403


def test_unsigned_chunks_with_a_trailing_checksum():
    key = make_bucket()
    crc = base64.b64encode(__import__("zlib").crc32(b"hello").to_bytes(4, "big")).decode()
    for checksum, status in ((crc, 200), ("AAAAAA==", 400)):
        headers, _ = signed_headers(key, "PUT", "/app-1/t", {"content-encoding": "aws-chunked", "x-amz-decoded-content-length": "5",
                                                             "x-amz-trailer": "x-amz-checksum-crc32"}, "STREAMING-UNSIGNED-PAYLOAD-TRAILER")
        body = f"5\r\nhello\r\n0\r\nx-amz-checksum-crc32:{checksum}\r\n\r\n".encode()
        assert admin.put("/app-1/t", content=body, headers=headers).status_code == status


def test_a_full_bucket_refuses_writes_but_not_deletes(s3):
    admin.patch("/_labb/buckets/app-1", headers=TOKEN, json={"max_mb": 1})
    s3.put_object(Bucket="app-1", Key="a", Body=b"x" * 700_000)
    with pytest.raises(ClientError) as e:
        s3.put_object(Bucket="app-1", Key="a", Body=b"y" * 700_000)
    assert code(e.value) == "QuotaExceeded"
    s3.delete_object(Bucket="app-1", Key="a")
    # Its history still counts, until that version is gone too
    with pytest.raises(ClientError):
        s3.put_object(Bucket="app-1", Key="b", Body=b"y" * 700_000)
    old = s3.list_object_versions(Bucket="app-1")["Versions"][0]["VersionId"]
    s3.delete_object(Bucket="app-1", Key="a", VersionId=old)
    s3.put_object(Bucket="app-1", Key="b", Body=b"y" * 700_000)


def test_how_much_history_is_kept(s3, store):
    admin.patch("/_labb/buckets/app-1", headers=TOKEN, json={"keep_versions": 2, "keep_days": 0})
    for n in range(5):
        s3.put_object(Bucket="app-1", Key="f", Body=str(n).encode())
    assert [v["size"] for v in store.history("app-1", "f")] == [1, 1, 1]
    # Older than keep_days since they were replaced: gone at the next tidy
    admin.patch("/_labb/buckets/app-1", headers=TOKEN, json={"keep_days": 1})
    store.prune(now=datetime.now(UTC) + timedelta(days=2))
    assert len(store.history("app-1", "f")) == 1
    # A deleted file's history goes the same way, and then its marker
    s3.delete_object(Bucket="app-1", Key="f")
    store.prune(now=datetime.now(UTC) + timedelta(days=2))
    assert store.history("app-1", "f") == []
    # Bytes no version has any more are let go of
    assert not list((store.folder / "blobs").glob("*/*"))


def test_the_same_bytes_are_kept_once(s3, store):
    for key in ("a", "b", "c"):
        s3.put_object(Bucket="app-1", Key=key, Body=b"same")
    assert len(list((store.folder / "blobs").glob("*/*"))) == 1
    s3.delete_object(Bucket="app-1", Key="a", VersionId=s3.head_object(Bucket="app-1", Key="a")["VersionId"])
    assert len(list((store.folder / "blobs").glob("*/*"))) == 1


def test_labbs_api_browses_and_restores():
    make_bucket()
    for path in ("docs/a.txt", "docs/b.txt", "top.txt"):
        assert admin.put("/_labb/buckets/app-1/file", params={"key": path}, content=b"v1 " + path.encode(),
                         headers={**TOKEN, "content-type": "text/plain"}).status_code == 200
    v2 = admin.put("/_labb/buckets/app-1/file", params={"key": "docs/a.txt"}, content=b"v2", headers=TOKEN).json()
    top = admin.get("/_labb/buckets/app-1/files", headers=TOKEN).json()
    assert top["folders"] == ["docs/"] and [f["key"] for f in top["files"]] == ["top.txt"]
    docs = admin.get("/_labb/buckets/app-1/files", params={"prefix": "docs/"}, headers=TOKEN).json()
    assert [(f["key"], f["versions"]) for f in docs["files"]] == [("docs/a.txt", 2), ("docs/b.txt", 1)]
    history = admin.get("/_labb/buckets/app-1/history", params={"key": "docs/a.txt"}, headers=TOKEN).json()["versions"]
    assert [v["latest"] for v in history] == [True, False] and history[0]["version"] == v2["version"]
    first = history[1]["version"]
    assert admin.get("/_labb/buckets/app-1/file", params={"key": "docs/a.txt", "version": first}, headers=TOKEN).content == b"v1 docs/a.txt"
    restored = admin.post("/_labb/buckets/app-1/restore", json={"key": "docs/a.txt", "version": first}, headers=TOKEN).json()
    assert restored["latest"] and admin.get("/_labb/buckets/app-1/file", params={"key": "docs/a.txt"}, headers=TOKEN).content == b"v1 docs/a.txt"
    assert len(admin.get("/_labb/buckets/app-1/history", params={"key": "docs/a.txt"}, headers=TOKEN).json()["versions"]) == 3
    # Deleted: out of the folder, still in its history, and back again
    assert admin.delete("/_labb/buckets/app-1/file", params={"key": "top.txt"}, headers=TOKEN).json()["deleted"]["deleted"] is True
    assert admin.get("/_labb/buckets/app-1/files", headers=TOKEN).json()["files"] == []
    old = admin.get("/_labb/buckets/app-1/history", params={"key": "top.txt"}, headers=TOKEN).json()["versions"][1]
    admin.post("/_labb/buckets/app-1/restore", json={"key": "top.txt", "version": old["version"]}, headers=TOKEN)
    assert [f["key"] for f in admin.get("/_labb/buckets/app-1/files", headers=TOKEN).json()["files"]] == ["top.txt"]
    state = admin.get("/_labb/buckets/app-1", headers=TOKEN).json()
    assert state["files"] == 3 and state["versions"] == 6
    assert admin.delete("/_labb/buckets/app-1", headers=TOKEN).status_code == 204
    assert admin.get("/_labb/buckets/app-1", headers=TOKEN).status_code == 404


def test_labbs_api_needs_the_token():
    assert admin.put("/_labb/buckets/app-1").status_code == 401
    assert admin.get("/_labb/buckets", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert admin.get("/_labb/health").json() == {"ok": True}
    assert admin.put("/_labb/buckets/Bad_Name", headers=TOKEN).status_code == 400


def test_a_backup_starts_from_its_snapshot(s3, store, tmp_path):
    s3.put_object(Bucket="app-1", Key="kept", Body=b"in the snapshot")
    store.snapshot()
    # After the snapshot: one new object, and the one it had deleted for good
    s3.put_object(Bucket="app-1", Key="later", Body=b"not in it")
    s3.delete_object(Bucket="app-1", Key="kept", VersionId=s3.head_object(Bucket="app-1", Key="kept")["VersionId"])
    store.conn.close()
    for name in ("storage.sqlite", "storage.sqlite-wal", "storage.sqlite-shm"):
        (tmp_path / name).unlink(missing_ok=True)
    again = Store(tmp_path)
    again.repair()
    row = again.get("app-1", "kept")
    with again.open_blob(row["blob"]) as f:
        assert f.read() == b"in the snapshot"
    assert again.get("app-1", "later") is None
    assert len(list((tmp_path / "blobs").glob("*/*"))) == 1


# The starters' helpers (spawner/starters/*/backend/storage.*), which apps use with no packages added
STARTERS = __import__("pathlib").Path(__file__).resolve().parents[2] / "spawner" / "starters"
HELPER_SCRIPT = """
(async () => {
  const loaded = await import(require("node:url").pathToFileURL(process.argv[1]).href);
  const storage = loaded.default ?? loaded;
  const first = await storage.put("notes/a b+é.txt", "one", "text/plain");
  await storage.put("notes/a b+é.txt", Buffer.from("two"));
  const out = { got: (await storage.get("notes/a b+é.txt")).toString(), files: await storage.files("notes/") };
  await storage.remove("notes/a b+é.txt");
  out.history = await storage.history("notes/a b+é.txt");
  await storage.restore("notes/a b+é.txt", first.version);
  out.restored = (await storage.get("notes/a b+é.txt")).toString();
  out.old = (await storage.get("notes/a b+é.txt", { version: first.version })).toString();
  try { await storage.get("nothing"); } catch (e) { out.missing = e instanceof storage.NotFound; }
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


def helper_env(endpoint, key) -> dict:
    return {"S3_ENDPOINT": endpoint, "S3_BUCKET": "app-1", "AWS_ACCESS_KEY_ID": key["access_key_id"],
            "AWS_SECRET_ACCESS_KEY": key["secret_access_key"], "AWS_REGION": "us-east-1"}


def test_the_python_starters_helper(endpoint, monkeypatch):
    import importlib.util
    path = STARTERS / "python" / "backend" / "storage.py"
    if not path.exists():
        pytest.skip("no spawner starters beside this checkout")
    for name, value in helper_env(endpoint, make_bucket()).items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("app_storage_helper", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    key = "notes/a b+é.txt"
    first = helper.put(key, "one", "text/plain")
    helper.put(key, b"two")
    assert helper.get(key) == b"two"
    assert [f["key"] for f in helper.files("notes/")] == [key]
    helper.delete(key)
    assert helper.files() == []
    history = helper.history(key)
    assert [v["deleted"] for v in history] == [True, False, False] and history[-1]["version"] == first["version"]
    helper.restore(key, first["version"])
    assert helper.get(key) == b"one"
    with pytest.raises(helper.NotFound):
        helper.get("nothing")


@pytest.mark.parametrize("helper", ["node/backend/storage.ts", "_helpers/storage.js"])
def test_the_node_starters_helper(endpoint, helper):
    """storage.ts for the TypeScript starter, storage.js for a Node server still in JavaScript"""
    import json
    import shutil
    import subprocess
    path = STARTERS / helper
    if not path.exists() or not shutil.which("node"):
        pytest.skip("no Node, or no spawner starters beside this checkout")
    env = {**__import__("os").environ, **helper_env(endpoint, make_bucket())}
    done = subprocess.run(["node", "-e", HELPER_SCRIPT, str(path)], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["got"] == "two" and [f["key"] for f in out["files"]] == ["notes/a b+é.txt"]
    assert [v["deleted"] for v in out["history"]] == [True, False, False]
    assert out["restored"] == "one" == out["old"] and out["missing"] is True
