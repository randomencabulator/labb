"""labb-storage: S3-compatible object storage for labb's apps, a bucket each, with every version of
every file kept (its history).

Apps reach it with any S3 client (boto3, the AWS SDK for JavaScript…), path-style
(`http://apps-storage:9000/<bucket>/<key>`), signed with AWS Signature Version 4 and the access
key of their bucket, which opens that bucket only. What it takes of S3's API:
- objects: PutObject (with If-None-Match: *), GetObject and HeadObject (ranges, conditions,
  `response-*` overrides, any version), CopyObject (within the bucket, any version: that's also how
  an old version is brought back), DeleteObject (a delete marker, or one version for good),
  DeleteObjects;
- multipart uploads: Create, UploadPart, Complete, Abort, ListParts, ListMultipartUploads;
- buckets: ListBuckets (the key's own), HeadBucket, GetBucketLocation, ListObjects (v1 and v2),
  ListObjectVersions, GetBucketVersioning (always Enabled: history can't be turned off);
- presigned URLs, and bodies sent whole, unsigned or in `aws-chunked` pieces (signed or not,
  with trailing checksums), checked against Content-MD5 and x-amz-checksum-crc32/sha1/sha256.
Anything else answers NotImplemented.

labb (the spawner) manages it under `/_labb/`, with the token (STORAGE_TOKEN, else the one in
STORAGE_TOKEN_FILE, made on the first start): `PUT|GET|PATCH|DELETE /_labb/buckets/<name>` (its
size limit and how much history it keeps), `POST /_labb/buckets/<name>/keys` (a new key, in place of
the one it had), and for the app's page: `GET .../files?prefix=` (one folder), `GET .../history?key=`,
`GET|PUT|DELETE .../file?key=&version=` and `POST .../restore`. `GET /_labb/health` is open.

Everything is kept in STORAGE_DATA (see store.py).
"""

import base64
import email.utils
import json
import os
import re
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from labb_storage import sigv4
from labb_storage.store import ALL, CHUNK, Exists, Full, NotFound, Store, parse_time

MB = 1024 * 1024
DATA = Path(os.getenv("STORAGE_DATA", "/data"))
TOKEN_FILE = os.getenv("STORAGE_TOKEN_FILE", "")
# The largest object (and part) taken in one request
MAX_OBJECT = int(os.getenv("STORAGE_MAX_OBJECT_MB", "5120")) * MB
# A bucket's defaults, when labb doesn't say
BUCKET_MB = int(os.getenv("STORAGE_BUCKET_MB", "1024"))
KEEP_VERSIONS = int(os.getenv("STORAGE_KEEP_VERSIONS", "20"))
KEEP_DAYS = int(os.getenv("STORAGE_KEEP_DAYS", "30"))
SNAPSHOT_MINUTES = float(os.getenv("STORAGE_SNAPSHOT_MINUTES", "60"))
REGION = os.getenv("STORAGE_REGION", "us-east-1")
NS = "http://s3.amazonaws.com/doc/2006-03-01/"
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
MAX_KEY = 1024
MAX_PARTS = 10_000
MAX_LIST = 1000
MAX_XML = MB
MAX_META = 2048
MAX_PIECE = 16 * MB
STREAMING = {"STREAMING-AWS4-HMAC-SHA256-PAYLOAD", "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER",
             "STREAMING-UNSIGNED-PAYLOAD-TRAILER"}
CHECKSUMS = ("crc32", "sha1", "sha256")
# Headers kept with an object besides x-amz-meta-*
KEPT_HEADERS = ("cache-control", "content-disposition", "content-encoding", "content-language", "expires")
# S3's subresources it doesn't have
UNSUPPORTED = {"acl", "policy", "cors", "lifecycle", "tagging", "encryption", "website", "logging", "notification",
               "replication", "ownershipControls", "publicAccessBlock", "object-lock", "accelerate", "requestPayment",
               "intelligent-tiering", "inventory", "metrics", "analytics", "retention", "legal-hold", "torrent",
               "attributes", "restore", "select", "policyStatus"}

store: Store | None = None


def the_store() -> Store:
    global store
    if store is None:
        store = Store(DATA, SNAPSHOT_MINUTES)
    return store


def load_token() -> str:
    """STORAGE_TOKEN, or the one in TOKEN_FILE, made there if there's none yet; "" without either"""
    if token := os.getenv("STORAGE_TOKEN", ""):
        return token
    if not TOKEN_FILE:
        return ""
    path = Path(TOKEN_FILE)
    try:
        if token := path.read_text().strip():
            return token
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(descriptor, "w") as file:
        file.write(token + "\n")
    os.replace(partial, path)
    return token


TOKEN = ""


def keep_tidy(stop: threading.Event):
    """Every hour, history past what buckets keep, old trash and unfinished uploads; a snapshot of
    the database for backups every SNAPSHOT_MINUTES"""
    last_tidy = last_snapshot = time.monotonic()
    while not stop.wait(60):
        now = time.monotonic()
        try:
            if now - last_tidy >= 3600:
                last_tidy = now
                the_store().prune()
                the_store().tidy()
            if SNAPSHOT_MINUTES and now - last_snapshot >= SNAPSHOT_MINUTES * 60:
                last_snapshot = now
                the_store().snapshot()
        except Exception as e:  # the loop must go on
            print(f"labb-storage: tidying failed: {e}", file=sys.stderr)


@asynccontextmanager
async def lifespan(_):
    found = the_store()
    found.repair()
    found.tidy()
    found.snapshot()
    stop = threading.Event()
    threading.Thread(target=keep_tidy, args=(stop,), daemon=True).start()
    yield
    stop.set()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# --- Answers -------------------------------------------------------------------------------------

class S3Error(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def xml(root: str, inner: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<{root} xmlns="{NS}">{inner}</{root}>'


def el(name: str, value) -> str:
    if isinstance(value, bool):
        value = "true" if value else "false"
    return f"<{name}>{escape(str(value))}</{name}>"


def xml_response(root: str, inner: str, status: int = 200, headers: dict | None = None) -> Response:
    return Response(xml(root, inner), status_code=status, media_type="application/xml", headers=headers)


def closing(request: Request, headers: dict) -> dict:
    """A refusal of a request with a body that may not have been read closes the connection: what's
    left of the body would be read as the next request"""
    if request.method in ("PUT", "POST"):
        return {**headers, "Connection": "close"}
    return headers


@app.exception_handler(S3Error)
async def s3_error(request: Request, e: S3Error):
    e.headers = closing(request, e.headers)
    if request.method == "HEAD":
        return Response(status_code=e.status, headers=e.headers)
    inner = el("Code", e.code) + el("Message", e.message) + el("Resource", request.url.path) + el("RequestId", secrets.token_hex(8))
    return Response(f'<?xml version="1.0" encoding="UTF-8"?>\n<Error>{inner}</Error>', status_code=e.status,
                    media_type="application/xml", headers=e.headers)


def http_date(text: str) -> str:
    return email.utils.format_datetime(parse_time(text).replace(microsecond=0), usegmt=True)


# --- Bodies --------------------------------------------------------------------------------------

def incomplete() -> S3Error:
    return S3Error(400, "IncompleteBody", "You did not provide the number of bytes specified by the Content-Length HTTP header")


class _Reader:
    """A request's body read by lines and by counts, for aws-chunked"""

    def __init__(self, stream):
        self.stream, self.buffer, self.done = stream.__aiter__(), bytearray(), False

    async def _more(self) -> bool:
        if self.done:
            return False
        try:
            self.buffer += await self.stream.__anext__()
        except StopAsyncIteration:
            self.done = True
            return False
        return True

    async def line(self) -> bytes | None:
        while (at := self.buffer.find(b"\r\n")) < 0:
            if len(self.buffer) > 4096:
                raise incomplete()
            if not await self._more():
                if self.buffer:
                    raise incomplete()
                return None
        line = bytes(self.buffer[:at])
        del self.buffer[:at + 2]
        return line

    async def exactly(self, count: int) -> bytes:
        while len(self.buffer) < count:
            if not await self._more():
                raise incomplete()
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data


async def _chunked(request: Request, auth: sigv4.Auth, trailers: dict):
    """aws-chunked: `<hex size>[;chunk-signature=<sig>]\\r\\n<data>\\r\\n` … ending with a 0-size
    piece and its trailing headers. Signed pieces are checked one after the other; the trailers'
    own signature isn't (the checksums they carry are checked against the data)."""
    reader = _Reader(request.stream())
    signed = auth.payload.startswith("STREAMING-AWS4-HMAC-SHA256-PAYLOAD")
    previous = auth.signature
    while True:
        line = await reader.line()
        if line is None:
            raise incomplete()
        size_text, _, extension = line.decode("latin-1").partition(";")
        try:
            size = int(size_text.strip(), 16)
        except ValueError:
            raise incomplete()
        if not 0 <= size <= MAX_PIECE:
            raise S3Error(400, "InvalidRequest", "An aws-chunked piece is too big")
        data = await reader.exactly(size)
        if signed:
            given = extension.strip().removeprefix("chunk-signature=")
            if not secrets.compare_digest(auth.chunk_signature(previous, data), given):
                raise S3Error(403, "SignatureDoesNotMatch", "A piece's signature doesn't match")
            previous = given
        if size == 0:
            break
        if await reader.exactly(2) != b"\r\n":
            raise incomplete()
        yield data
    while (line := await reader.line()) not in (None, b""):
        name, _, value = line.decode("latin-1").partition(":")
        trailers[name.strip().lower()] = value.strip()


async def _decoded(request: Request, auth: sigv4.Auth, trailers: dict):
    if auth.payload.startswith("STREAMING-"):
        if auth.payload not in STREAMING:
            raise S3Error(501, "NotImplemented", f"{auth.payload} isn't taken")
        async for data in _chunked(request, auth, trailers):
            yield data
    else:
        async for data in request.stream():
            if data:
                yield data


def wanted_checksums(request: Request) -> set[str]:
    named = {h.removeprefix("x-amz-checksum-") for h in request.headers if h.startswith("x-amz-checksum-")}
    named |= {t.strip().lower().removeprefix("x-amz-checksum-") for t in request.headers.get("x-amz-trailer", "").split(",")}
    return named & set(CHECKSUMS)


def declared_size(request: Request) -> int | None:
    text = request.headers.get("x-amz-decoded-content-length") or request.headers.get("content-length")
    try:
        return int(text) if text is not None else None
    except ValueError:
        raise S3Error(400, "InvalidArgument", "Content-Length isn't a number")


async def receive(request: Request, auth: sigv4.Auth, incoming, limit: int) -> dict:
    """The body into `incoming`, checked against what the request says it is; the checksums it
    gave that were checked, to send back"""
    declared = declared_size(request)
    if declared is not None and declared > limit:
        raise S3Error(400, "EntityTooLarge", f"Your proposed upload exceeds the maximum allowed size ({limit // MB} MB)")
    trailers: dict = {}
    async for data in _decoded(request, auth, trailers):
        incoming.write(data)
        if incoming.size > limit:
            raise S3Error(400, "EntityTooLarge", f"Your proposed upload exceeds the maximum allowed size ({limit // MB} MB)")
    if request.headers.get("x-amz-decoded-content-length") and incoming.size != declared:
        raise incomplete()
    if re.fullmatch(r"[0-9a-f]{64}", auth.payload) and incoming.sha256.hexdigest() != auth.payload:
        raise S3Error(400, "XAmzContentSHA256Mismatch", "The provided 'x-amz-content-sha256' header does not match what was computed.")
    if md5 := request.headers.get("content-md5"):
        try:
            given = base64.b64decode(md5, validate=True)
        except ValueError:
            raise S3Error(400, "InvalidDigest", "The Content-MD5 you specified was invalid.")
        if given != incoming.md5.digest():
            raise S3Error(400, "BadDigest", "The Content-MD5 you specified did not match what we received.")
    checked = {}
    for algorithm in CHECKSUMS:
        name = f"x-amz-checksum-{algorithm}"
        given = request.headers.get(name) or trailers.get(name)
        if given is None:
            continue
        worked_out = incoming.checksum(algorithm)
        if worked_out is not None and worked_out != given:
            raise S3Error(400, "BadDigest", f"The {algorithm.upper()} you specified did not match the calculated checksum.")
        checked[name] = given
    incoming.close()
    return checked


async def small_body(request: Request, auth: sigv4.Auth) -> bytes:
    incoming = the_store().incoming(wanted_checksums(request))
    try:
        await receive(request, auth, incoming, MAX_XML)
        return incoming.path.read_bytes()
    finally:
        incoming.discard()


def parse_xml(data: bytes):
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise S3Error(400, "MalformedXML", "The XML you provided was not well-formed or did not validate against our published schema.")
    # Without namespaces, so <Key> is found whether the client sent S3's or none
    for node in root.iter():
        node.tag = node.tag.rpartition("}")[2]
    return root


# --- What an object is ---------------------------------------------------------------------------

def metadata(request: Request) -> tuple[str | None, dict]:
    meta = {name: value for name, value in request.headers.items() if name.startswith("x-amz-meta-")}
    for name in KEPT_HEADERS:
        if (value := request.headers.get(name)) is not None:
            if name == "content-encoding":
                value = ",".join(v.strip() for v in value.split(",") if v.strip() and v.strip() != "aws-chunked")
                if not value:
                    continue
            meta[name] = value
    if sum(len(k) + len(v) for k, v in meta.items() if k.startswith("x-amz-meta-")) > MAX_META:
        raise S3Error(400, "MetadataTooLarge", "Your metadata headers exceed the maximum allowed metadata size (2 KB).")
    return request.headers.get("content-type"), meta


def object_headers(row: dict) -> dict:
    headers = {"ETag": f'"{row["etag"]}"', "Last-Modified": http_date(row["created"]), "x-amz-version-id": row["vid"],
               "Accept-Ranges": "bytes", "Content-Type": row["content_type"] or "binary/octet-stream"}
    headers.update(row["meta"])
    return headers


def checked_key(key: str) -> str:
    if not key or len(key.encode()) > MAX_KEY or "\0" in key:
        raise S3Error(400, "KeyTooLongError" if key else "InvalidArgument", "A key is 1 to 1024 bytes")
    return key


def parse_range(text: str, size: int) -> tuple[int, int] | None:
    """(start, end inclusive), None for the whole thing"""
    found = re.fullmatch(r"bytes=(\d*)-(\d*)", text.strip())
    if not found or found[1] == found[2] == "":
        return None
    if found[1] == "":
        length = int(found[2])
        if length == 0:
            raise S3Error(416, "InvalidRange", "The requested range is not satisfiable", {"Content-Range": f"bytes */{size}"})
        return max(0, size - length), size - 1
    start = int(found[1])
    end = min(int(found[2]), size - 1) if found[2] else size - 1
    if start >= size or start > end:
        raise S3Error(416, "InvalidRange", "The requested range is not satisfiable", {"Content-Range": f"bytes */{size}"})
    return start, end


def _when(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None


def conditions(request: Request, row: dict):
    """If-Match, If-None-Match, If-Modified-Since and If-Unmodified-Since, as S3 has them"""
    etag = f'"{row["etag"]}"'
    modified = parse_time(row["created"]).replace(microsecond=0)
    match, none_match = request.headers.get("if-match"), request.headers.get("if-none-match")
    if match and match.strip() not in ("*", etag) and etag not in [m.strip() for m in match.split(",")]:
        raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
    if not match and (since := _when(request.headers.get("if-unmodified-since"))) and modified > since:
        raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
    if none_match and (none_match.strip() == "*" or etag in [m.strip() for m in none_match.split(",")]):
        raise S3Error(304, "NotModified", "Not Modified", {"ETag": etag})
    if not none_match and (since := _when(request.headers.get("if-modified-since"))) and modified <= since:
        raise S3Error(304, "NotModified", "Not Modified", {"ETag": etag})


def blob_chunks(digest: str, start: int, length: int):
    with the_store().open_blob(digest) as source:
        source.seek(start)
        while length > 0 and (data := source.read(min(CHUNK, length))):
            length -= len(data)
            yield data


def send_object(request: Request, row: dict, overrides: dict | None = None) -> Response:
    """A version's bytes (or HEAD's headers), whole or a range"""
    conditions(request, row)
    headers = object_headers(row)
    for name, value in (overrides or {}).items():
        headers[name] = value
    size, status, start = row["size"], 200, 0
    length = size
    if (wanted := request.headers.get("range")) and size:
        found = parse_range(wanted, size)
        if found:
            start, end = found
            length, status = end - start + 1, 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)
    return StreamingResponse(blob_chunks(row["blob"], start, length), status_code=status, headers=headers)


# --- Listings ------------------------------------------------------------------------------------

def _past(prefix: str) -> str:
    """The first text after every one that starts with `prefix`"""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _token(start: str, seq: int | None) -> str:
    return base64.urlsafe_b64encode(json.dumps([start, seq]).encode()).decode()


def _untoken(token: str) -> tuple[str, int | None]:
    try:
        start, seq = json.loads(base64.urlsafe_b64decode(token.encode()))
        assert isinstance(start, str) and (seq is None or isinstance(seq, int))
        return start, seq
    except (ValueError, AssertionError, TypeError):
        raise S3Error(400, "InvalidArgument", "The continuation token provided is incorrect")


def listing(fetch, prefix: str, delimiter: str, start: str, seq: int | None, max_keys: int, by_version: bool = False):
    """Entries ("object", row) and ("prefix", common prefix) from (start, seq) on, as S3 lists them:
    keys under `prefix`, those with `delimiter` after it rolled up into one prefix each. `fetch(start,
    seq, limit)` gives rows in order after (start, seq): with seq None, from the key after `start`;
    else `start`'s rows before that seq (ALL: all of them). `by_version`: rows are versions, so going
    on is from a version, not the next key. Answers the entries and where to go on from (None at the end)."""
    entries = []
    if start < prefix:
        start, seq = prefix, ALL
    while len(entries) <= max_keys:
        rows = fetch(start, seq, MAX_LIST)
        if not rows:
            break
        rolled = False
        for row in rows:
            key = row["key"]
            if not key.startswith(prefix):
                rows = []
                break
            rest = key[len(prefix):]
            if delimiter and delimiter in rest:
                common = prefix + rest[:rest.index(delimiter) + len(delimiter)]
                entries.append(("prefix", common, (_past(common), ALL)))
                start, seq = _past(common), ALL
                rolled = True
                break
            start, seq = key, row["seq"] if by_version else None
            entries.append(("object", row, (start, seq)))
            if len(entries) > max_keys:
                break
        if not rows or (not rolled and len(rows) < MAX_LIST and len(entries) <= max_keys):
            break
    more = len(entries) > max_keys
    entries = entries[:max_keys]
    after = entries[-1][2] if more and entries else None
    return [(kind, value) for kind, value, _ in entries], after


def latest_fetch(bucket: str):
    def latest(start: str, seq: int | None, limit: int):
        return the_store().latest_from(bucket, start, seq is not None, limit)
    return latest


def versions_fetch(bucket: str):
    def versions(start: str, seq: int | None, limit: int):
        return the_store().versions_from(bucket, start, seq, limit)
    return versions


def max_keys_of(query) -> int:
    try:
        return max(0, min(int(query.get("max-keys", MAX_LIST)), MAX_LIST))
    except ValueError:
        raise S3Error(400, "InvalidArgument", "max-keys must be a number")


def list_objects(bucket: str, query) -> Response:
    v2 = query.get("list-type") == "2"
    prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
    url = query.get("encoding-type") == "url"
    out = (lambda text: quote(text, safe="/")) if url else (lambda text: text)
    max_keys = max_keys_of(query)
    if v2 and (token := query.get("continuation-token")):
        start, seq = _untoken(token)
    else:
        start, seq = (query.get("start-after", "") if v2 else query.get("marker", "")), None
    entries, after = listing(latest_fetch(bucket), prefix, delimiter, start, seq, max_keys) if max_keys else ([], None)
    inner = el("Name", bucket) + el("Prefix", out(prefix)) + el("MaxKeys", max_keys) + el("IsTruncated", after is not None)
    if delimiter:
        inner += el("Delimiter", out(delimiter))
    if url:
        inner += el("EncodingType", "url")
    if v2:
        inner += el("KeyCount", len(entries))
        if token := query.get("continuation-token"):
            inner += el("ContinuationToken", token)
        if after:
            inner += el("NextContinuationToken", _token(*after))
        if start_after := query.get("start-after"):
            inner += el("StartAfter", out(start_after))
    else:
        inner += el("Marker", out(query.get("marker", "")))
        if after:
            last = entries[-1]
            inner += el("NextMarker", out(last[1] if last[0] == "prefix" else last[1]["key"]))
    for kind, value in entries:
        if kind == "prefix":
            inner += f"<CommonPrefixes>{el('Prefix', out(value))}</CommonPrefixes>"
        else:
            inner += ("<Contents>" + el("Key", out(value["key"])) + el("LastModified", value["created"])
                      + el("ETag", f'"{value["etag"]}"') + el("Size", value["size"]) + el("StorageClass", "STANDARD") + "</Contents>")
    return xml_response("ListBucketResult", inner)


def list_versions(bucket: str, query) -> Response:
    prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
    url = query.get("encoding-type") == "url"
    out = (lambda text: quote(text, safe="/")) if url else (lambda text: text)
    max_keys = max_keys_of(query)
    key_marker, version_marker = query.get("key-marker", ""), query.get("version-id-marker", "")
    seq = None
    if key_marker and version_marker:
        found = the_store().get(bucket, key_marker, version_marker)
        if found is None:
            raise S3Error(400, "InvalidArgument", "Invalid version id specified")
        seq = found["seq"]
    entries, after = listing(versions_fetch(bucket), prefix, delimiter, key_marker, seq, max_keys, True) if max_keys else ([], None)
    inner = (el("Name", bucket) + el("Prefix", out(prefix)) + el("KeyMarker", out(key_marker)) + el("VersionIdMarker", version_marker)
             + el("MaxKeys", max_keys) + el("IsTruncated", after is not None))
    if delimiter:
        inner += el("Delimiter", out(delimiter))
    if url:
        inner += el("EncodingType", "url")
    if after:
        last = entries[-1]
        if last[0] == "prefix":
            inner += el("NextKeyMarker", out(last[1]))
        else:
            inner += el("NextKeyMarker", out(last[1]["key"])) + el("NextVersionIdMarker", last[1]["vid"])
    for kind, value in entries:
        if kind == "prefix":
            inner += f"<CommonPrefixes>{el('Prefix', out(value))}</CommonPrefixes>"
        elif value["marker"]:
            inner += ("<DeleteMarker>" + el("Key", out(value["key"])) + el("VersionId", value["vid"]) + el("IsLatest", value["latest"])
                      + el("LastModified", value["created"]) + "</DeleteMarker>")
        else:
            inner += ("<Version>" + el("Key", out(value["key"])) + el("VersionId", value["vid"]) + el("IsLatest", value["latest"])
                      + el("LastModified", value["created"]) + el("ETag", f'"{value["etag"]}"') + el("Size", value["size"])
                      + el("StorageClass", "STANDARD") + "</Version>")
    return xml_response("ListVersionsResult", inner)


# --- S3 ------------------------------------------------------------------------------------------

def room_for(bucket: str, request: Request):
    """Refused before the body is read, when what it says it is can't fit"""
    size = declared_size(request)
    found = the_store().bucket(bucket)
    if size and found and found["max_bytes"] is not None and the_store().usage(bucket)["bytes"] + size > found["max_bytes"]:
        raise full()


def full() -> S3Error:
    return S3Error(403, "QuotaExceeded", "The bucket is full (its files and their history count): delete files or old versions")


async def put_object(request: Request, auth: sigv4.Auth, bucket: str, key: str) -> Response:
    if request.headers.get("x-amz-copy-source"):
        return copy_object(request, bucket, key)
    content_type, meta = metadata(request)
    room_for(bucket, request)
    incoming = the_store().incoming(wanted_checksums(request))
    try:
        checked = await receive(request, auth, incoming, MAX_OBJECT)
        try:
            row = the_store().put(bucket, key, incoming, content_type, meta, if_none_match=request.headers.get("if-none-match") == "*")
        except Full:
            raise full()
        except Exists:
            raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
    finally:
        incoming.discard()
    return Response(headers={"ETag": f'"{row["etag"]}"', "x-amz-version-id": row["vid"], **checked})


def copy_source(request: Request, bucket: str) -> dict:
    text = unquote(request.headers["x-amz-copy-source"]).lstrip("/")
    path, _, version = text.partition("?versionId=")
    source_bucket, _, source_key = path.partition("/")
    if source_bucket != bucket:
        raise S3Error(403, "AccessDenied", "Access Denied: copies are within the key's own bucket")
    found = the_store().get(bucket, source_key, version or None)
    if found is None:
        raise S3Error(404, "NoSuchVersion" if version else "NoSuchKey", "The specified version does not exist." if version else "The specified key does not exist.")
    if found["marker"]:
        raise S3Error(400 if version else 404, "InvalidRequest" if version else "NoSuchKey",
                      "The source of a copy request may not specifically refer to a delete marker by version id." if version
                      else "The specified key does not exist.")
    return {**found, "from_version": bool(version)}


def copy_object(request: Request, bucket: str, key: str) -> Response:
    source = copy_source(request, bucket)
    replace = request.headers.get("x-amz-metadata-directive", "COPY").upper() == "REPLACE"
    if source["key"] == key and not source["from_version"] and not replace:
        raise S3Error(400, "InvalidRequest", "This copy request is illegal because it is trying to copy an object to itself "
                                             "without changing the object's metadata, storage class, website redirect location or encryption attributes.")
    content_type, meta = metadata(request) if replace else (None, None)
    try:
        row = the_store().copy(bucket, key, source, content_type, meta)
    except Full:
        raise full()
    inner = el("ETag", f'"{row["etag"]}"') + el("LastModified", row["created"])
    return xml_response("CopyObjectResult", inner, headers={"x-amz-version-id": row["vid"], "x-amz-copy-source-version-id": source["vid"]})


def get_object(request: Request, bucket: str, key: str) -> Response:
    vid = request.query_params.get("versionId")
    row = the_store().get(bucket, key, vid)
    if row is None:
        if vid:
            raise S3Error(404, "NoSuchVersion", "The specified version does not exist.")
        raise S3Error(404, "NoSuchKey", "The specified key does not exist.")
    if row["marker"]:
        headers = {"x-amz-delete-marker": "true", "x-amz-version-id": row["vid"], "Last-Modified": http_date(row["created"])}
        if vid:
            raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource.", headers)
        raise S3Error(404, "NoSuchKey", "The specified key does not exist.", headers)
    overrides = {name: request.query_params[f"response-{name}"] for name in
                 ("content-type", "content-language", "expires", "cache-control", "content-disposition", "content-encoding")
                 if f"response-{name}" in request.query_params}
    return send_object(request, row, overrides)


def delete_object(bucket: str, key: str, vid: str | None) -> Response:
    found = the_store().delete(bucket, key, vid)
    headers = {}
    if found and vid:
        headers["x-amz-version-id"] = found["vid"]
        if found["marker"]:
            headers["x-amz-delete-marker"] = "true"
    elif found:
        headers = {"x-amz-delete-marker": "true", "x-amz-version-id": found["vid"]}
    return Response(status_code=204, headers=headers)


async def delete_objects(request: Request, auth: sigv4.Auth, bucket: str) -> Response:
    root = parse_xml(await small_body(request, auth))
    quiet = (root.findtext("Quiet") or "").strip().lower() == "true"
    objects = root.findall("Object")
    if len(objects) > 1000:
        raise S3Error(400, "MalformedXML", "At most 1000 keys can be deleted at once")
    inner = ""
    for found in objects:
        key, vid = found.findtext("Key") or "", (found.findtext("VersionId") or None)
        try:
            checked_key(key)
            done = the_store().delete(bucket, key, vid)
        except S3Error as e:
            inner += "<Error>" + el("Key", key) + el("Code", e.code) + el("Message", e.message) + "</Error>"
            continue
        if quiet:
            continue
        inner += "<Deleted>" + el("Key", key)
        if vid:
            inner += el("VersionId", vid)
            if done and done["marker"]:
                inner += el("DeleteMarker", True) + el("DeleteMarkerVersionId", vid)
        elif done:
            inner += el("DeleteMarker", True) + el("DeleteMarkerVersionId", done["vid"])
        inner += "</Deleted>"
    return xml_response("DeleteResult", inner)


def the_upload(bucket: str, key: str, upload: str) -> dict:
    found = the_store().upload(bucket, key, upload)
    if found is None:
        raise S3Error(404, "NoSuchUpload", "The specified upload does not exist. The upload ID may be invalid, or the upload "
                                           "may have been aborted or completed.")
    return found


async def upload_part(request: Request, auth: sigv4.Auth, bucket: str, key: str) -> Response:
    query = request.query_params
    if request.headers.get("x-amz-copy-source"):
        raise S3Error(501, "NotImplemented", "UploadPartCopy isn't taken: copy the object whole")
    upload = the_upload(bucket, key, query["uploadId"])
    try:
        number = int(query["partNumber"])
    except ValueError:
        number = 0
    if not 1 <= number <= MAX_PARTS:
        raise S3Error(400, "InvalidArgument", "Part number must be an integer between 1 and 10000, inclusive")
    room_for(bucket, request)
    incoming = the_store().incoming(wanted_checksums(request))
    try:
        checked = await receive(request, auth, incoming, MAX_OBJECT)
        try:
            etag = the_store().put_part(bucket, upload["id"], number, incoming)
        except Full:
            raise full()
    finally:
        incoming.discard()
    return Response(headers={"ETag": f'"{etag}"', **checked})


async def complete_upload(request: Request, auth: sigv4.Auth, bucket: str, key: str) -> Response:
    upload = the_upload(bucket, key, request.query_params["uploadId"])
    root = parse_xml(await small_body(request, auth))
    have = the_store().parts(upload["id"])
    chosen, last = [], 0
    for part in root.findall("Part"):
        try:
            number = int(part.findtext("PartNumber") or "")
        except ValueError:
            raise S3Error(400, "MalformedXML", "A part has no PartNumber")
        if number <= last:
            raise S3Error(400, "InvalidPartOrder", "The list of parts was not in ascending order. Parts must be ordered by part number.")
        last = number
        found = have.get(number)
        if found is None or (part.findtext("ETag") or "").strip().strip('"') != found["md5"]:
            raise S3Error(400, "InvalidPart", "One or more of the specified parts could not be found. The part may not have been "
                                              "uploaded, or the specified entity tag may not match the part's entity tag.")
        chosen.append((number, found))
    if not chosen:
        raise S3Error(400, "MalformedXML", "You must specify at least one part")
    if sum(p["size"] for _, p in chosen) > MAX_OBJECT:
        raise S3Error(400, "EntityTooLarge", f"Your proposed upload exceeds the maximum allowed size ({MAX_OBJECT // MB} MB)")
    try:
        row = await run_in_threadpool(the_store().finish_upload, bucket, key, upload, chosen)
    except Full:
        raise full()
    except NotFound:
        raise S3Error(404, "NoSuchUpload", "The specified upload does not exist.")
    inner = el("Location", f"/{bucket}/{quote(key)}") + el("Bucket", bucket) + el("Key", key) + el("ETag", f'"{row["etag"]}"')
    return xml_response("CompleteMultipartUploadResult", inner, headers={"x-amz-version-id": row["vid"]})


def list_parts(bucket: str, key: str, upload_id: str) -> Response:
    upload = the_upload(bucket, key, upload_id)
    inner = (el("Bucket", bucket) + el("Key", key) + el("UploadId", upload["id"]) + el("StorageClass", "STANDARD")
             + el("PartNumberMarker", 0) + el("MaxParts", MAX_PARTS) + el("IsTruncated", False))
    for number, part in the_store().parts(upload["id"]).items():
        inner += ("<Part>" + el("PartNumber", number) + el("LastModified", part["created"]) + el("ETag", f'"{part["md5"]}"')
                  + el("Size", part["size"]) + "</Part>")
    return xml_response("ListPartsResult", inner)


def list_uploads(bucket: str, query) -> Response:
    prefix = query.get("prefix", "")
    rows = the_store().conn.execute("SELECT * FROM uploads WHERE bucket = ? ORDER BY key, created LIMIT ?", (bucket, MAX_LIST)).fetchall()
    inner = (el("Bucket", bucket) + el("KeyMarker", "") + el("UploadIdMarker", "") + el("Prefix", prefix)
             + el("MaxUploads", MAX_LIST) + el("IsTruncated", False))
    for row in rows:
        if row["key"].startswith(prefix):
            inner += ("<Upload>" + el("Key", row["key"]) + el("UploadId", row["id"]) + el("Initiated", row["created"])
                      + el("StorageClass", "STANDARD") + "</Upload>")
    return xml_response("ListMultipartUploadsResult", inner)


async def bucket_request(request: Request, auth: sigv4.Auth, bucket: str) -> Response:
    query, method = request.query_params, request.method
    if UNSUPPORTED & set(query):
        raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")
    if method == "HEAD":
        return Response(headers={"x-amz-bucket-region": REGION})
    if method == "GET":
        if "versioning" in query:
            return xml_response("VersioningConfiguration", el("Status", "Enabled"))
        if "location" in query:
            return xml_response("LocationConstraint", "" if REGION == "us-east-1" else escape(REGION))
        if "versions" in query:
            return list_versions(bucket, query)
        if "uploads" in query:
            return list_uploads(bucket, query)
        return list_objects(bucket, query)
    if method == "PUT":
        if "versioning" in query:
            status = parse_xml(await small_body(request, auth)).findtext("Status") or ""
            if status.strip() != "Enabled":
                raise S3Error(400, "InvalidArgument", "This bucket always keeps its files' history: versioning stays Enabled")
            return Response()
        if not query:
            raise S3Error(409, "BucketAlreadyOwnedByYou", "Your previous request to create the named bucket succeeded and you already own it.")
    if method == "POST" and "delete" in query:
        return await delete_objects(request, auth, bucket)
    if method == "DELETE" and not query:
        raise S3Error(403, "AccessDenied", "Access Denied: the bucket goes when its app does")
    raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")


async def object_request(request: Request, auth: sigv4.Auth, bucket: str, key: str) -> Response:
    query, method = request.query_params, request.method
    checked_key(key)
    if UNSUPPORTED & set(query):
        raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")
    if method in ("GET", "HEAD"):
        if "uploadId" in query:
            return list_parts(bucket, key, query["uploadId"])
        return get_object(request, bucket, key)
    if method == "PUT":
        if "uploadId" in query or "partNumber" in query:
            if "uploadId" not in query or "partNumber" not in query:
                raise S3Error(400, "InvalidRequest", "A part needs both uploadId and partNumber")
            return await upload_part(request, auth, bucket, key)
        return await put_object(request, auth, bucket, key)
    if method == "POST":
        if "uploads" in query:
            content_type, meta = metadata(request)
            upload = the_store().start_upload(bucket, key, content_type, meta)
            return xml_response("InitiateMultipartUploadResult", el("Bucket", bucket) + el("Key", key) + el("UploadId", upload))
        if "uploadId" in query:
            return await complete_upload(request, auth, bucket, key)
    if method == "DELETE":
        if "uploadId" in query:
            upload = the_upload(bucket, key, query["uploadId"])
            the_store().abort_upload(upload["id"])
            return Response(status_code=204)
        return delete_object(bucket, key, query.get("versionId"))
    raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")


# --- labb's own API --------------------------------------------------------------------------------

def authorized(request: Request):
    if not TOKEN or not secrets.compare_digest(request.headers.get("authorization", ""), f"Bearer {TOKEN}"):
        raise HTTPException(401, "A token is needed: Authorization: Bearer <token>")


def named(name: str) -> str:
    if not BUCKET.fullmatch(name):
        raise HTTPException(400, "A bucket's name is 3 to 63 lowercase letters, digits and hyphens")
    return name


def existing(name: str) -> dict:
    found = the_store().bucket(named(name))
    if found is None:
        raise HTTPException(404, "No such bucket")
    return found


def state(name: str) -> dict:
    found = existing(name)
    return {"name": name, "created": found["created"], "max_bytes": found["max_bytes"], "keep_versions": found["keep_versions"],
            "keep_days": found["keep_days"], **the_store().usage(name)}


def summary(row: dict) -> dict:
    return {"key": row["key"], "version": row["vid"], "size": row["size"], "modified": row["created"], "latest": row["latest"],
            "deleted": row["marker"], "etag": row["etag"], "content_type": row["content_type"]}


class BucketSettings(BaseModel):
    max_mb: int | None = Field(default=None, ge=1, le=10_000_000)
    keep_versions: int | None = Field(default=None, ge=0, le=10_000)
    keep_days: int | None = Field(default=None, ge=0, le=36_500)


def _changes(body: BucketSettings) -> dict:
    changes = {}
    if body.max_mb is not None:
        changes["max_bytes"] = body.max_mb * MB
    if body.keep_versions is not None:
        changes["keep_versions"] = body.keep_versions
    if body.keep_days is not None:
        changes["keep_days"] = body.keep_days
    return changes


@app.get("/_labb/health")
def health():
    return {"ok": True}


@app.get("/_labb/buckets", dependencies=[Depends(authorized)])
def list_buckets_admin():
    return [state(name) for name in the_store().buckets()]


@app.put("/_labb/buckets/{name}", dependencies=[Depends(authorized)])
def put_bucket(name: str, body: BucketSettings = Body(default_factory=BucketSettings)):
    """The bucket, made if it isn't there, with these settings (the defaults for a new one's missing ones)"""
    named(name)
    the_store().ensure_bucket(name, (body.max_mb or BUCKET_MB) * MB, KEEP_VERSIONS if body.keep_versions is None else body.keep_versions,
                              KEEP_DAYS if body.keep_days is None else body.keep_days)
    the_store().change_bucket(name, **_changes(body))
    return state(name)


@app.get("/_labb/buckets/{name}", dependencies=[Depends(authorized)])
def get_bucket(name: str):
    return state(name)


@app.patch("/_labb/buckets/{name}", dependencies=[Depends(authorized)])
def change_bucket(name: str, body: BucketSettings):
    existing(name)
    the_store().change_bucket(name, **_changes(body))
    return state(name)


@app.delete("/_labb/buckets/{name}", dependencies=[Depends(authorized)], status_code=204)
def drop_bucket(name: str):
    if the_store().bucket(named(name)):
        the_store().drop_bucket(name)
    return Response(status_code=204)


@app.post("/_labb/buckets/{name}/keys", dependencies=[Depends(authorized)])
def new_key(name: str):
    """A new key for the bucket; the one it had stops working"""
    existing(name)
    access_key, secret = the_store().new_key(name)
    return {"access_key_id": access_key, "secret_access_key": secret, "bucket": name, "region": REGION}


@app.get("/_labb/buckets/{name}/files", dependencies=[Depends(authorized)])
def list_files(name: str, prefix: str = "", cursor: str = "", limit: int = 200):
    """One folder: its files (the newest version of each) and the folders in it"""
    existing(name)
    try:
        start, seq = _untoken(cursor) if cursor else ("", None)
        entries, after = listing(latest_fetch(name), prefix, "/", start, seq, max(1, min(limit, MAX_LIST)))
    except S3Error as e:
        raise HTTPException(400, e.message)
    files = [value for kind, value in entries if kind == "object"]
    return {"prefix": prefix, "folders": [value for kind, value in entries if kind == "prefix"],
            "files": [{**summary(row), "versions": the_store().version_count(name, row["key"])} for row in files],
            "next": _token(*after) if after else None}


@app.get("/_labb/buckets/{name}/history", dependencies=[Depends(authorized)])
def file_history(name: str, key: str):
    """A file's versions, newest first, delete markers among them"""
    existing(name)
    rows = the_store().history(name, key)
    if not rows:
        raise HTTPException(404, "No such file")
    return {"key": key, "versions": [summary(row) for row in rows]}


@app.get("/_labb/buckets/{name}/file", dependencies=[Depends(authorized)])
def download_file(name: str, key: str, request: Request, version: str | None = None):
    existing(name)
    row = the_store().get(name, key, version)
    if row is None or row["marker"]:
        raise HTTPException(404, "That version is a deletion" if row else "No such file")
    try:
        return send_object(request, row)
    except S3Error as e:
        raise HTTPException(e.status, e.message)


@app.put("/_labb/buckets/{name}/file", dependencies=[Depends(authorized)])
async def upload_file(name: str, key: str, request: Request):
    """A file sent as the body, as the key's newest version"""
    existing(name)
    try:
        checked_key(key)
        room_for(name, request)
    except S3Error as e:
        raise HTTPException(e.status if e.status != 403 else 413, e.message, headers=closing(request, {}))
    incoming = the_store().incoming()
    try:
        async for data in request.stream():
            incoming.write(data)
            if incoming.size > MAX_OBJECT:
                raise HTTPException(413, f"A file can be {MAX_OBJECT // MB} MB at most")
        try:
            row = the_store().put(name, key, incoming, request.headers.get("content-type"), {})
        except Full:
            raise HTTPException(413, full().message)
    finally:
        incoming.discard()
    return summary(row)


@app.delete("/_labb/buckets/{name}/file", dependencies=[Depends(authorized)])
def delete_file(name: str, key: str, version: str | None = None):
    """Without a version, the file deleted (its history kept); with one, that version gone for good"""
    existing(name)
    found = the_store().delete(name, key, version)
    if found is None and version:
        raise HTTPException(404, "No such version")
    return {"deleted": summary(found) if found else None}


class Restore(BaseModel):
    key: str
    version: str


@app.post("/_labb/buckets/{name}/restore", dependencies=[Depends(authorized)])
def restore_file(name: str, body: Restore):
    """A version back as the file's newest; the versions after it stay in its history"""
    existing(name)
    try:
        return summary(the_store().restore(name, body.key, body.version))
    except NotFound:
        raise HTTPException(404, "No such version (or it's a deletion)")
    except Full:
        raise HTTPException(413, full().message)


# --- Everything else is S3 -------------------------------------------------------------------------

@app.api_route("/{path:path}", methods=["GET", "HEAD", "PUT", "POST", "DELETE"], include_in_schema=False)
async def s3(request: Request, path: str):
    raw_path = request.scope.get("raw_path", b"").decode("latin-1").split("?", 1)[0] or "/"
    raw_query = request.scope.get("query_string", b"").decode("latin-1")
    bucket_text, _, key_text = raw_path.lstrip("/").partition("/")
    bucket, key = unquote(bucket_text), unquote(key_text)
    try:
        auth = sigv4.verify(request.method, raw_path, raw_query, request.headers, dict(request.query_params),
                            the_store().credentials)
    except sigv4.AuthError as e:
        raise S3Error(e.status, e.code, e.message)
    if not bucket:
        if request.method != "GET":
            raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource.")
        found = the_store().bucket(auth.bucket)
        inner = "<Buckets>" + (
            "<Bucket>" + el("Name", auth.bucket) + el("CreationDate", found["created"]) + "</Bucket>" if found else "") + "</Buckets>"
        return xml_response("ListAllMyBucketsResult", inner)
    if bucket != auth.bucket:
        raise S3Error(403, "AccessDenied", "Access Denied")
    if the_store().bucket(bucket) is None:
        raise S3Error(404, "NoSuchBucket", "The specified bucket does not exist")
    if not key_text:
        return await bucket_request(request, auth, bucket)
    return await object_request(request, auth, bucket, key)


def main():
    global TOKEN
    TOKEN = load_token()
    if TOKEN_FILE and not os.getenv("STORAGE_TOKEN"):
        print(f"labb-storage: the token for labb's API is in {TOKEN_FILE}", file=sys.stderr)
    if not TOKEN:
        print("labb-storage: no STORAGE_TOKEN or STORAGE_TOKEN_FILE, so labb's API (/_labb/) refuses everything", file=sys.stderr)
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "9000")), log_level="warning")


if __name__ == "__main__":
    main()
