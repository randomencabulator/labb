"""This app's storage: files in a bucket of its own on labb's storage (S3), with every version of
each file kept, so one that was overwritten or deleted can be read or brought back. Its owner turns
storage on, on the app's page (Storage); labb gives the app S3_ENDPOINT, S3_BUCKET and the AWS_*
key then. Only from the server: pages in the browser ask this app's server, which asks storage.

    import storage
    storage.put("photos/cat.jpg", data, "image/jpeg")   # {"version", "etag"}
    storage.get("photos/cat.jpg")                       # bytes; storage.NotFound if there's none
    storage.files("photos/")                            # [{"key", "size", "modified"}], every one under photos/
    storage.delete("photos/cat.jpg")                    # out of files(); its history stays
    storage.history("photos/cat.jpg")                   # [{"version", "size", "modified", "latest", "deleted"}], newest first
    storage.get("photos/cat.jpg", version=v)            # an older version
    storage.restore("photos/cat.jpg", v)                # that version back as the newest

Keys are paths of your choosing ("users/42/avatar.png"); keep each user's files under a prefix
of theirs. Any S3 client works too (boto3, with path-style addressing).
"""

import datetime
import hashlib
import hmac
import os
import urllib.error
import urllib.parse
import urllib.request
from xml.etree import ElementTree

ENDPOINT = os.environ.get("S3_ENDPOINT", "").rstrip("/")
BUCKET = os.environ.get("S3_BUCKET", "")
KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "")
SECRET = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
REGION = os.environ.get("AWS_REGION", "us-east-1")
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
TIMEOUT = 300


class StorageError(Exception):
    pass


class NotFound(StorageError):
    pass


def available() -> bool:
    return bool(ENDPOINT and BUCKET and KEY_ID and SECRET)


def _quote(text: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(text, safe=safe)


def _signing_key(day: str) -> bytes:
    key = ("AWS4" + SECRET).encode()
    for part in (day, REGION, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def call(method: str, key: str = "", query: dict | None = None, body: bytes = b"", headers: dict | None = None):
    """One signed request to the bucket (Signature Version 4): (body, headers)"""
    if not available():
        raise StorageError("This app has no storage yet: its owner turns it on, on its page (Storage)")
    path = f"/{BUCKET}/{_quote(key, '-_.~/')}"
    query_text = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted((query or {}).items()))
    now = datetime.datetime.now(datetime.UTC)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = hashlib.sha256(body).hexdigest()
    signed = {"host": urllib.parse.urlsplit(ENDPOINT).netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    signed |= {name.lower(): value for name, value in (headers or {}).items() if name.lower().startswith("x-amz-")}
    names = sorted(signed)
    canonical = "\n".join([method, path, query_text, "".join(f"{n}:{signed[n]}\n" for n in names), ";".join(names), payload])
    scope = f"{day}/{REGION}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signature = hmac.new(_signing_key(day), to_sign.encode(), hashlib.sha256).hexdigest()
    sent = {**(headers or {}), "x-amz-content-sha256": payload, "x-amz-date": amz_date,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={KEY_ID}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"}
    request = urllib.request.Request(ENDPOINT + path + (f"?{query_text}" if query_text else ""), method=method, headers=sent,
                                     data=body if method in ("PUT", "POST") else None)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.read(), response.headers
    except urllib.error.HTTPError as e:
        text = e.read()
        try:
            root = ElementTree.fromstring(text)
            code, message = root.findtext("Code") or "", root.findtext("Message") or ""
        except ElementTree.ParseError:
            code, message = "", e.reason
        if e.code == 404 and code in ("NoSuchKey", "NoSuchVersion", ""):
            raise NotFound(f"{key} isn't in storage" + (f" ({message})" if message else "")) from None
        raise StorageError(f"Storage said {e.code} {code}: {message}") from None
    except urllib.error.URLError as e:
        raise StorageError(f"Couldn't reach storage at {ENDPOINT}: {e.reason}") from None


def put(key: str, data: bytes | str, content_type: str | None = None) -> dict:
    """A file, as the newest version of `key`"""
    body = data.encode() if isinstance(data, str) else data
    _, headers = call("PUT", key, body=body, headers={"Content-Type": content_type or "application/octet-stream"})
    return {"version": headers.get("x-amz-version-id"), "etag": (headers.get("ETag") or "").strip('"')}


def get(key: str, version: str | None = None) -> bytes:
    body, _ = call("GET", key, {"versionId": version} if version else None)
    return body


def delete(key: str, version: str | None = None):
    """Without a version, the file is deleted and its history kept; with one, that version is gone for good"""
    call("DELETE", key, {"versionId": version} if version else None)


def files(prefix: str = "") -> list[dict]:
    """Every file under `prefix` (all of them with ""), as its newest version"""
    found, token = [], None
    while True:
        query = {"list-type": "2", "prefix": prefix, **({"continuation-token": token} if token else {})}
        root = ElementTree.fromstring(call("GET", query=query)[0])
        found += [{"key": c.findtext(NS + "Key"), "size": int(c.findtext(NS + "Size") or 0), "modified": c.findtext(NS + "LastModified")}
                  for c in root.iter(NS + "Contents")]
        if root.findtext(NS + "IsTruncated") != "true":
            return found
        token = root.findtext(NS + "NextContinuationToken")


def history(key: str) -> list[dict]:
    """A file's versions, newest first; a deletion is one with `deleted`"""
    found, markers = [], {}
    while True:
        root = ElementTree.fromstring(call("GET", query={"versions": "", "prefix": key, **markers})[0])
        for item in root:
            if item.tag in (NS + "Version", NS + "DeleteMarker") and item.findtext(NS + "Key") == key:
                found.append({"version": item.findtext(NS + "VersionId"), "size": int(item.findtext(NS + "Size") or 0),
                              "modified": item.findtext(NS + "LastModified"), "latest": item.findtext(NS + "IsLatest") == "true",
                              "deleted": item.tag == NS + "DeleteMarker"})
        if root.findtext(NS + "IsTruncated") != "true":
            return found
        markers = {"key-marker": root.findtext(NS + "NextKeyMarker") or "", "version-id-marker": root.findtext(NS + "NextVersionIdMarker") or ""}


def restore(key: str, version: str) -> dict:
    """An older version back as the newest; the ones after it stay in the history"""
    _, headers = call("PUT", key, headers={"x-amz-copy-source": f"/{BUCKET}/{_quote(key, '-_.~/')}?versionId={_quote(version)}"})
    return {"version": headers.get("x-amz-version-id")}
