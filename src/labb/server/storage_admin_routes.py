"""Settings → Storage's routes, `/admin/storage…`, for admins: every bucket (storage_admin.py), its
files and their versions. Downloads are always attachments (apps.safe_download): what's in a bucket is
what apps' users uploaded."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from labb.server import apps
from labb.server.auth_routes import admin_user
from labb.server.storage_admin import (StorageAdminError, bucket, bucket_path, change, delete_file, enabled, files, history, make,
                                       new_key, overview, remove, restore)

router = APIRouter(prefix="/admin/storage", dependencies=[Depends(admin_user)])


class NewBucket(apps.KeepHistory):
    name: str = Field(min_length=3, max_length=63)
    max_mb: int | None = Field(default=None, ge=1, le=10_000_000)


class BucketChange(apps.KeepHistory):
    # 0: back to the server's size (app_storage_mb)
    max_mb: int | None = Field(default=None, ge=0, le=10_000_000)


def _path(name: str) -> str:
    try:
        return bucket_path(name)
    except StorageAdminError as e:
        raise HTTPException(e.status, str(e))


async def _answer(work, *args):
    try:
        return await run_in_threadpool(work, *args)
    except StorageAdminError as e:
        raise HTTPException(e.status, str(e))


@router.get("")
async def get_overview():
    """Every bucket, whose it is and how much it holds, and the total"""
    if not enabled():
        return {"available": False, "buckets": []}
    return await _answer(overview)


@router.post("/buckets")
async def make_bucket(body: NewBucket):
    """A bucket of the admins' own; its key is in this answer only"""
    return await _answer(make, body.name, body.max_mb, body.keep_versions, body.keep_days)


@router.get("/buckets/{name}")
async def get_bucket(name: str):
    return await _answer(bucket, name)


@router.patch("/buckets/{name}")
async def change_bucket(name: str, body: BucketChange):
    return await _answer(change, name, body.max_mb, body.keep_versions, body.keep_days)


@router.post("/buckets/{name}/keys")
async def replace_key(name: str):
    """A new key; an app's goes to the app, one of the admins' buckets is in this answer only"""
    return await _answer(new_key, name)


@router.delete("/buckets/{name}")
async def remove_bucket(name: str):
    return await _answer(remove, name)


@router.get("/buckets/{name}/files")
async def bucket_files(name: str, prefix: str = "", cursor: str = ""):
    return await _answer(files, name, prefix, cursor)


@router.get("/buckets/{name}/history")
async def file_history(name: str, key: str):
    return await _answer(history, name, key)


@router.get("/buckets/{name}/download")
async def download(name: str, key: str, version: str | None = None):
    """A version of a file, always as a download"""
    response = await apps.download(f"{_path(name)}/file", key=key, **({"version": version} if version else {}))
    return apps.safe_download(response, key)


@router.put("/buckets/{name}/file")
async def upload(name: str, key: str, request: Request):
    return await apps.upload(f"{_path(name)}/file", request, key=apps.checked_key(key))


@router.delete("/buckets/{name}/file")
async def remove_file(name: str, key: str, version: str | None = None):
    return await _answer(delete_file, name, key, version)


@router.post("/buckets/{name}/restore")
async def restore_file(name: str, body: apps.FileVersion):
    return await _answer(restore, name, body.key, body.version)
