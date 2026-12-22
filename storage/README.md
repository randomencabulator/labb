# labb-storage

S3-compatible object storage for [labb](../README.md)'s apps: each app that turns storage on gets a
bucket of its own and a key that opens only that bucket, and every version of every file is kept
(its history), so an overwritten or deleted file can be read or brought back.

Apps use any S3 client. labb gives them the usual variables, so most clients need only path-style
addressing set:

```python
import boto3, os
from botocore.config import Config

s3 = boto3.client("s3", config=Config(s3={"addressing_style": "path"}, signature_version="s3v4"))
bucket = os.environ["S3_BUCKET"]
s3.put_object(Bucket=bucket, Key="photos/cat.jpg", Body=data, ContentType="image/jpeg")
s3.list_object_versions(Bucket=bucket, Prefix="photos/cat.jpg")   # its history
```

```js
import { S3Client } from "@aws-sdk/client-s3";
const s3 = new S3Client({ forcePathStyle: true });   // AWS_ENDPOINT_URL_S3, AWS_REGION and the key from the environment
```

| Variable | |
| --- | --- |
| `S3_ENDPOINT`, `AWS_ENDPOINT_URL_S3` | `http://apps-storage:9000`, on the apps' network |
| `S3_BUCKET` | The app's bucket, `app-<id>` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Its key |
| `AWS_REGION` | `us-east-1` (any region signs; it's only part of the signature) |

The starters' `backend/storage.py` and `backend/storage.ts` wrap this with no packages to add.

## What it takes of S3

- **Objects:** PutObject (also with `If-None-Match: *`), GetObject and HeadObject (ranges, `If-*`
  conditions, `response-*` overrides, any version), CopyObject (within the bucket, from any version),
  DeleteObject, DeleteObjects.
- **Multipart uploads:** Create, UploadPart, Complete, Abort, ListParts, ListMultipartUploads.
- **Buckets:** ListBuckets (the key's own), HeadBucket, GetBucketLocation, ListObjects and
  ListObjectsV2 (prefix, delimiter, pages, `encoding-type=url`), ListObjectVersions,
  GetBucketVersioning.
- **Signing:** Signature Version 4 in the header or a presigned URL (and version 2 presigned URLs,
  which boto3 makes unless told `signature_version="s3v4"`). Bodies are sent whole, unsigned, or as
  `aws-chunked` (signed pieces, or unsigned with trailing checksums, as current SDKs do), checked
  against `Content-MD5` and `x-amz-checksum-crc32`/`sha1`/`sha256`.

Anything else (ACLs, policies, lifecycle rules, tagging…) answers `NotImplemented`. A key can't
make, remove or reach any other bucket. The service isn't published: only apps and the spawner
reach it, so presigned URLs work from an app's server, not from people's browsers.

## History

Versioning is always on and can't be suspended. A write is a new version; deleting without a
version id puts a delete marker on top (the file is gone from listings, its versions stay);
deleting a version id removes that version for good. To bring an old version back, copy it onto its
own key (`CopySource` with its `VersionId`), or use **Restore** on the app's Storage tab.

How much history stays is the bucket's, set on that tab: `keep_versions` older versions of each
file at most (20 by default; 0 keeps none), and none older than `keep_days` since they were replaced
(30 by default; 0 for no limit by age). Once a deleted file's versions are all gone, so is its
marker. A bucket's size limit counts every version it keeps, so a full bucket takes deletes but
refuses writes (`QuotaExceeded`) until files or old versions are removed.

## labb's API

Under `/_labb/`, with `Authorization: Bearer <token>` (`STORAGE_TOKEN`, else the one it makes in
`STORAGE_TOKEN_FILE` on its first start). The spawner uses it; people reach it through their app's
page.

| | |
| --- | --- |
| `GET /_labb/health` | Open; `{"ok": true}` |
| `PUT /_labb/buckets/<name>` | Makes the bucket if it isn't there; body `{"max_mb", "keep_versions", "keep_days"}`, each optional |
| `GET`, `PATCH`, `DELETE /_labb/buckets/<name>` | Its settings and usage (`bytes` counting history, `current_bytes`, `files`, `versions`); changing them; removing it with everything in it |
| `POST /_labb/buckets/<name>/keys` | A new key (`access_key_id`, `secret_access_key`); the one before stops working |
| `GET /_labb/buckets/<name>/files?prefix=&cursor=` | One folder: `folders`, `files` (each its newest version and how many it has), `next` |
| `GET /_labb/buckets/<name>/history?key=` | A file's versions, newest first, deletions among them |
| `GET`, `PUT`, `DELETE /_labb/buckets/<name>/file?key=&version=` | Download a version, upload a new one, delete the file (or one version for good) |
| `POST /_labb/buckets/<name>/restore` | `{"key", "version"}`: that version back as the newest |

## On disk

In `STORAGE_DATA` (`/data`, the `apps-storage-data` volume):

- `storage.sqlite`: buckets, keys (secrets encrypted with `secret.key`), versions, uploads.
- `blobs/<ab>/<sha256>`: each distinct content once, whichever versions share it (restoring an
  old version copies nothing). A blob nothing has any more goes to `trash/` for two days first.
- `snapshot.sqlite`: the database copied every `STORAGE_SNAPSHOT_MINUTES` (60), which backups take
  instead of the live file. Started without `storage.sqlite`, the service starts from it and brings
  back from the trash the blobs it names.

| Setting | Default | |
| --- | --- | --- |
| `STORAGE_MAX_OBJECT_MB` | 5120 | The largest object, or part of one, in one request |
| `STORAGE_BUCKET_MB` | 1024 | A bucket's size when labb doesn't give one |
| `STORAGE_KEEP_VERSIONS`, `STORAGE_KEEP_DAYS` | 20, 30 | A new bucket's history, when labb doesn't say |

## Development

```bash
uv sync
uv run pytest      # boto3 against a real server on a free port
```
