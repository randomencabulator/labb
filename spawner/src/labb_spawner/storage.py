"""Apps' storage: a bucket each on labb-storage (storage/: S3, with every version of every file
kept), reached by the apps on their network and by the spawner with its token.

Turning it on makes the bucket `app-<id>` and a key that opens only it, which appdata keeps
encrypted; the app's server gets them as S3_ENDPOINT, S3_BUCKET and the AWS_* variables S3 clients
read. The bucket's size is the limit `app_storage_mb` (its history counts), set again whenever its
state is read, so a changed limit reaches it, unless an admin set the bucket's own (`sizes`, kept
in SPAWNER_DATA/storage-sizes.json). A scratch copy gets an empty bucket of its own,
`scratch-<id>`, removed with it. Admins can also make buckets of their own (shared ones, any other
name), whose key they're given once, to put in apps' settings or anything else on the apps' network.
"""

import json
import os
import re
from pathlib import Path

import httpx
from fastapi import HTTPException

MB = 1024 * 1024
URL = os.getenv("APPS_STORAGE_URL", "").rstrip("/")
# Where apps reach it, if not where the spawner does
ENDPOINT = os.getenv("APPS_STORAGE_ENDPOINT", "").rstrip("/") or URL
TOKEN = os.getenv("APPS_STORAGE_TOKEN", "")
TOKEN_FILE = os.getenv("APPS_STORAGE_TOKEN_FILE", "")
# A bucket's size (limits.py: app_storage_mb)
SIZE_LIMIT = int(os.getenv("APP_STORAGE_MB", "1024")) * MB
# What a new bucket keeps of its files' history
KEEP_VERSIONS = 20
KEEP_DAYS = 30
VARIABLES = {"S3_ENDPOINT", "S3_BUCKET", "AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION"}

client = httpx.Client(timeout=httpx.Timeout(60, connect=5))
# What uploads are sent through (the tests' stand-in); None: the network
async_transport = None


class StorageError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def available() -> bool:
    return bool(URL)


def bucket_of(app_id: str) -> str:
    return f"app-{app_id}"


# S3's rule for a bucket's name, as labb-storage takes it
NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")


def kind_of(bucket: str) -> str:
    """An app's, a scratch copy's, or one an admin made"""
    return "app" if bucket.startswith("app-") else "scratch" if bucket.startswith("scratch-") else "shared"


def _sizes_file() -> Path:
    from labb_spawner import sources
    return sources.DATA / "storage-sizes.json"


def sizes() -> dict[str, int]:
    """The sizes admins set, in bytes, by bucket"""
    try:
        found = json.loads(_sizes_file().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in found.items() if isinstance(v, int)} if isinstance(found, dict) else {}


def set_size(bucket: str, size: int | None):
    """A bucket's own size, or None for the server's (`app_storage_mb`)"""
    found = sizes()
    if size is None:
        found.pop(bucket, None)
    else:
        found[bucket] = size
    path = _sizes_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(found))
    temporary.replace(path)


def _token() -> str:
    """Read on every call: the service may have made its file after the spawner started"""
    if TOKEN or not TOKEN_FILE:
        return TOKEN
    try:
        return Path(TOKEN_FILE).read_text().strip()
    except OSError:
        return ""


def _headers() -> dict:
    return {"Authorization": f"Bearer {_token()}"}


def _checked(response: httpx.Response) -> httpx.Response:
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        raise StorageError(502 if response.status_code == 401 else response.status_code, str(detail)[:500])
    return response


def call(method: str, path: str, **kwargs) -> httpx.Response:
    if not URL:
        raise StorageError(503, "This server has no storage for apps (APPS_STORAGE_URL isn't set)")
    try:
        return _checked(client.request(method, f"{URL}/_labb{path}", headers=_headers(), **kwargs))
    except httpx.HTTPError as e:
        raise StorageError(503, f"Couldn't reach the apps' storage: {e}")


def errors(work):
    """A call's failure as the HTTPException the spawner answers with"""
    try:
        return work()
    except StorageError as e:
        raise HTTPException(e.status, e.message)


def size_limit(bucket: str | None = None) -> int:
    """The bucket's size: an admin's for it, else the server's"""
    if bucket is not None and (own := sizes().get(bucket)):
        return own
    from labb_spawner import limits
    return limits.get("app_storage_mb")


def create(bucket: str, keep_versions: int = KEEP_VERSIONS, keep_days: int = KEEP_DAYS) -> dict:
    """The bucket, made, and a new key for it: {"bucket", "access_key_id", "secret_access_key", "region"}"""
    call("PUT", f"/buckets/{bucket}", json={"max_mb": max(1, size_limit(bucket) // MB), "keep_versions": keep_versions,
                                            "keep_days": keep_days})
    return call("POST", f"/buckets/{bucket}/keys").json()


def drop(bucket: str):
    call("DELETE", f"/buckets/{bucket}")
    if bucket in sizes():
        set_size(bucket, None)


def buckets() -> list[dict]:
    """Every bucket, with how much it holds"""
    return call("GET", "/buckets").json()


def exists(bucket: str) -> bool:
    try:
        call("GET", f"/buckets/{bucket}")
    except StorageError as e:
        if e.status == 404:
            return False
        raise
    return True


def new_key(bucket: str) -> dict:
    """A new key for the bucket, in place of the one it had"""
    return call("POST", f"/buckets/{bucket}/keys").json()


def resize(bucket: str, size: int | None) -> dict:
    """The bucket's own size (None: the server's), set now"""
    set_size(bucket, size)
    return call("PATCH", f"/buckets/{bucket}", json={"max_mb": max(1, size_limit(bucket) // MB)}).json()


def state(bucket: str) -> dict:
    found = call("GET", f"/buckets/{bucket}").json()
    wanted = size_limit(bucket)
    if found.get("max_bytes") != wanted:
        found = call("PATCH", f"/buckets/{bucket}", json={"max_mb": max(1, wanted // MB)}).json()
    return found


def change(bucket: str, keep_versions: int | None, keep_days: int | None) -> dict:
    return call("PATCH", f"/buckets/{bucket}", json={"keep_versions": keep_versions, "keep_days": keep_days}).json()


def files(bucket: str, prefix: str, cursor: str) -> dict:
    return call("GET", f"/buckets/{bucket}/files", params={"prefix": prefix, "cursor": cursor}).json()


def history(bucket: str, key: str) -> dict:
    return call("GET", f"/buckets/{bucket}/history", params={"key": key}).json()


def restore(bucket: str, key: str, version: str) -> dict:
    return call("POST", f"/buckets/{bucket}/restore", json={"key": key, "version": version}).json()


def delete(bucket: str, key: str, version: str | None) -> dict:
    return call("DELETE", f"/buckets/{bucket}/file", params={"key": key, **({"version": version} if version else {})}).json()


def download(bucket: str, key: str, version: str | None) -> httpx.Response:
    """A version's bytes, streamed: close the answer when it's sent"""
    if not URL:
        raise StorageError(503, "This server has no storage for apps")
    request = client.build_request("GET", f"{URL}/_labb/buckets/{bucket}/file", headers=_headers(),
                                   params={"key": key, **({"version": version} if version else {})})
    try:
        response = client.send(request, stream=True)
    except httpx.HTTPError as e:
        raise StorageError(503, f"Couldn't reach the apps' storage: {e}")
    if response.status_code >= 400:
        response.read()
        response.close()
        _checked(response)
    return response


async def upload(bucket: str, key: str, content_type: str | None, body) -> dict:
    """A file as the key's newest version; `body` is an async iterator of bytes, sent on as it comes"""
    if not URL:
        raise StorageError(503, "This server has no storage for apps")
    headers = {**_headers(), **({"Content-Type": content_type} if content_type else {})}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=5), transport=async_transport) as sender:
            response = await sender.put(f"{URL}/_labb/buckets/{bucket}/file", params={"key": key}, headers=headers, content=body)
    except httpx.HTTPError as e:
        raise StorageError(503, f"Couldn't reach the apps' storage: {e}")
    return _checked(response).json()


def environment(held: dict) -> dict[str, str]:
    """What an app's server gets for its bucket"""
    return {"S3_ENDPOINT": ENDPOINT, "AWS_ENDPOINT_URL_S3": ENDPOINT, "S3_BUCKET": held["bucket"],
            "AWS_ACCESS_KEY_ID": held["access_key_id"], "AWS_SECRET_ACCESS_KEY": held["secret_access_key"],
            "AWS_REGION": held.get("region") or "us-east-1"}
