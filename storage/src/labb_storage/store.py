"""What labb-storage keeps: buckets, their keys, every version of every object, and the bytes.

On disk (the data folder):
- `storage.sqlite`: buckets, keys (their secrets encrypted with `secret.key`), versions, and
  multipart uploads with their parts.
- `blobs/<ab>/<sha256>`: each distinct content once, whichever versions (or buckets) have it. A blob
  is never changed, only removed once nothing has it any more: moved to `trash/` first, and gone
  after TRASH_DAYS, so a snapshot of the database from before still finds its bytes.
- `snapshot.sqlite`: a copy of the database as it was at one moment, made every SNAPSHOT_MINUTES;
  backups take it instead of the live one. Started without `storage.sqlite`, the service starts
  from it, and `repair` brings back from `trash/` the blobs it needs.
- `tmp/`: uploads as they come in, moved into `blobs/` once they're whole and checked.

History is always on, as with S3's versioning: a write is a new version, a delete without a
version is a delete marker on top of the older ones, and a version can be read, removed for good
or brought back as the newest (`restore`). How much history stays is the bucket's: `keep_versions`
older versions of each object at most, none older than `keep_days` (0: no limit by age).
A bucket's `max_bytes` counts every version it keeps and its unfinished uploads.
"""

import base64
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

TRASH_DAYS = 2
# Multipart uploads nobody finished are removed after this
UPLOAD_DAYS = 7
CHUNK = 1024 * 1024
# One past every version's seq: "from the start of this key"
ALL = 2**62

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    name TEXT PRIMARY KEY, created TEXT NOT NULL, max_bytes INTEGER,
    keep_versions INTEGER NOT NULL, keep_days INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS keys (
    access_key TEXT PRIMARY KEY, bucket TEXT NOT NULL, secret TEXT NOT NULL, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS keys_bucket ON keys (bucket);
CREATE TABLE IF NOT EXISTS versions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, bucket TEXT NOT NULL, key TEXT NOT NULL, vid TEXT NOT NULL UNIQUE,
    latest INTEGER NOT NULL, marker INTEGER NOT NULL, blob TEXT, size INTEGER NOT NULL, etag TEXT NOT NULL,
    content_type TEXT, meta TEXT NOT NULL, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS versions_key ON versions (bucket, key, seq);
CREATE INDEX IF NOT EXISTS versions_latest ON versions (bucket, key) WHERE latest = 1;
CREATE INDEX IF NOT EXISTS versions_blob ON versions (blob);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY, bucket TEXT NOT NULL, key TEXT NOT NULL, content_type TEXT, meta TEXT NOT NULL,
    created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS parts (
    upload TEXT NOT NULL, number INTEGER NOT NULL, blob TEXT NOT NULL, size INTEGER NOT NULL, md5 TEXT NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY (upload, number));
CREATE INDEX IF NOT EXISTS parts_blob ON parts (blob);
"""


class Full(Exception):
    """A write that would take the bucket past its size"""


class Exists(Exception):
    """A write with If-None-Match: * to a key that has an object"""


class NotFound(Exception):
    pass


def now_text(moment: datetime | None = None) -> str:
    """UTC to the millisecond, as S3 writes it; compares as text"""
    moment = moment or datetime.now(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


class Incoming:
    """An upload's bytes as they come, into a file of tmp/, with what they hash to. `checksums` are
    the x-amz-checksum algorithms to work out too (crc32, sha1, sha256)."""

    def __init__(self, folder: Path, checksums: set[str] = frozenset()):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / uuid.uuid4().hex
        self.file = open(self.path, "wb")
        self.size = 0
        self.md5, self.sha256 = hashlib.md5(), hashlib.sha256()
        self.sha1 = hashlib.sha1() if "sha1" in checksums else None
        self.crc32 = 0 if "crc32" in checksums else None

    def write(self, data: bytes):
        self.file.write(data)
        self.size += len(data)
        self.md5.update(data)
        self.sha256.update(data)
        if self.sha1 is not None:
            self.sha1.update(data)
        if self.crc32 is not None:
            self.crc32 = zlib.crc32(data, self.crc32)

    def checksum(self, algorithm: str) -> str | None:
        """The base64 value S3 gives for an algorithm, or None for one not worked out"""
        if algorithm == "sha256":
            return base64.b64encode(self.sha256.digest()).decode()
        if algorithm == "sha1" and self.sha1 is not None:
            return base64.b64encode(self.sha1.digest()).decode()
        if algorithm == "crc32" and self.crc32 is not None:
            return base64.b64encode(self.crc32.to_bytes(4, "big")).decode()
        return None

    def close(self):
        if not self.file.closed:
            self.file.close()

    def discard(self):
        self.close()
        self.path.unlink(missing_ok=True)


class Store:
    def __init__(self, folder: Path, snapshot_minutes: float = 60):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.snapshot_minutes = snapshot_minutes
        live, snapshot = self.folder / "storage.sqlite", self.folder / "snapshot.sqlite"
        if not live.exists() and snapshot.exists():
            # A backup brought back: its snapshot becomes the database
            shutil.copyfile(snapshot, live)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(live, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._fernet = Fernet(self._key())

    # --- Where things are -------------------------------------------------------------------

    def _key(self) -> bytes:
        path = self.folder / "secret.key"
        if not path.exists():
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as file:
                file.write(Fernet.generate_key())
        return path.read_bytes().strip()

    def blob_path(self, digest: str) -> Path:
        return self.folder / "blobs" / digest[:2] / digest

    def _trash_path(self, digest: str) -> Path:
        return self.folder / "trash" / digest

    def open_blob(self, digest: str):
        """A blob to read; from the trash if it was just let go of while its version was being read"""
        try:
            return open(self.blob_path(digest), "rb")
        except FileNotFoundError:
            return open(self._trash_path(digest), "rb")

    def incoming(self, checksums: set[str] = frozenset()) -> Incoming:
        return Incoming(self.folder / "tmp", checksums)

    def _transaction(self):
        return _Transaction(self)

    # --- Buckets and keys -------------------------------------------------------------------

    def bucket(self, name: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM buckets WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def ensure_bucket(self, name: str, max_bytes: int | None, keep_versions: int, keep_days: int) -> dict:
        """The bucket, made if it isn't there; its settings as given"""
        with self._transaction():
            self.conn.execute(
                "INSERT INTO buckets (name, created, max_bytes, keep_versions, keep_days) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (name) DO NOTHING", (name, now_text(), max_bytes, keep_versions, keep_days))
        return self.bucket(name)

    def change_bucket(self, name: str, **settings) -> dict:
        allowed = {"max_bytes", "keep_versions", "keep_days"}
        with self._transaction():
            for column, value in settings.items():
                if column in allowed:
                    self.conn.execute(f"UPDATE buckets SET {column} = ? WHERE name = ?", (value, name))
        self.prune(name)
        return self.bucket(name)

    def drop_bucket(self, name: str):
        """The bucket and everything in it, its history too"""
        with self._transaction():
            blobs = [r[0] for r in self.conn.execute("SELECT blob FROM versions WHERE bucket = ? AND blob IS NOT NULL", (name,))]
            blobs += [r[0] for r in self.conn.execute(
                "SELECT blob FROM parts WHERE upload IN (SELECT id FROM uploads WHERE bucket = ?)", (name,))]
            self.conn.execute("DELETE FROM parts WHERE upload IN (SELECT id FROM uploads WHERE bucket = ?)", (name,))
            for table in ("uploads", "versions", "keys"):
                self.conn.execute(f"DELETE FROM {table} WHERE bucket = ?", (name,))
            self.conn.execute("DELETE FROM buckets WHERE name = ?", (name,))
            self._release(set(blobs))

    def buckets(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT name FROM buckets ORDER BY name")]

    def new_key(self, bucket: str) -> tuple[str, str]:
        """A new access key for the bucket, in place of any it had"""
        access_key = "LB" + secrets.token_hex(9).upper()
        secret = secrets.token_urlsafe(30)
        with self._transaction():
            self.conn.execute("DELETE FROM keys WHERE bucket = ?", (bucket,))
            self.conn.execute("INSERT INTO keys (access_key, bucket, secret, created) VALUES (?, ?, ?, ?)",
                              (access_key, bucket, self._fernet.encrypt(secret.encode()).decode(), now_text()))
        return access_key, secret

    def credentials(self, access_key: str) -> tuple[str, str] | None:
        """(bucket, secret) for an access key"""
        row = self.conn.execute("SELECT bucket, secret FROM keys WHERE access_key = ?", (access_key,)).fetchone()
        if not row:
            return None
        try:
            return row["bucket"], self._fernet.decrypt(row["secret"].encode()).decode()
        except InvalidToken:
            return None

    def usage(self, bucket: str) -> dict:
        found = self.conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS bytes, COALESCE(SUM(1 - marker), 0) AS versions, "
            "COALESCE(SUM(CASE WHEN latest = 1 AND marker = 0 THEN 1 ELSE 0 END), 0) AS files, "
            "COALESCE(SUM(CASE WHEN latest = 1 THEN size ELSE 0 END), 0) AS current_bytes "
            "FROM versions WHERE bucket = ?", (bucket,)).fetchone()
        uploading = self.conn.execute(
            "SELECT COALESCE(SUM(size), 0) FROM parts WHERE upload IN (SELECT id FROM uploads WHERE bucket = ?)",
            (bucket,)).fetchone()[0]
        return {"bytes": found["bytes"] + uploading, "current_bytes": found["current_bytes"], "files": found["files"],
                "versions": found["versions"], "uploading_bytes": uploading}

    def _check_room(self, bucket: str, adding: int):
        limit = (self.bucket(bucket) or {}).get("max_bytes")
        if limit is not None and self.usage(bucket)["bytes"] + adding > limit:
            raise Full()

    # --- Objects ------------------------------------------------------------------------------

    def get(self, bucket: str, key: str, vid: str | None = None) -> dict | None:
        """The newest version of a key (a delete marker if that's what's on top), or one version"""
        if vid is None:
            row = self.conn.execute("SELECT * FROM versions WHERE bucket = ? AND key = ? AND latest = 1", (bucket, key)).fetchone()
        else:
            row = self.conn.execute("SELECT * FROM versions WHERE bucket = ? AND key = ? AND vid = ?", (bucket, key, vid)).fetchone()
        return _row(row)

    def _keep_blob(self, incoming: Incoming) -> str:
        """The upload's bytes in blobs/, by what they hash to (one already there stays as it is)"""
        incoming.close()
        digest = incoming.sha256.hexdigest()
        target = self.blob_path(digest)
        if target.exists():
            incoming.path.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(incoming.path, target)
            self._trash_path(digest).unlink(missing_ok=True)
        return digest

    def _add_version(self, bucket: str, key: str, *, blob: str | None, size: int, etag: str, content_type: str | None,
                     meta: dict, marker: bool = False) -> dict:
        vid = secrets.token_hex(16)
        self.conn.execute("UPDATE versions SET latest = 0 WHERE bucket = ? AND key = ? AND latest = 1", (bucket, key))
        self.conn.execute(
            "INSERT INTO versions (bucket, key, vid, latest, marker, blob, size, etag, content_type, meta, created) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (bucket, key, vid, int(marker), blob, size, etag, content_type, json.dumps(meta), now_text()))
        self._prune_key(bucket, key)
        return self.get(bucket, key, vid)

    def put(self, bucket: str, key: str, incoming: Incoming, content_type: str | None, meta: dict,
            if_none_match: bool = False) -> dict:
        """The upload as the key's newest version. Full or Exists leave the upload for the caller to discard."""
        with self._transaction():
            if if_none_match and (found := self.get(bucket, key)) and not found["marker"]:
                raise Exists()
            self._check_room(bucket, incoming.size)
            blob = self._keep_blob(incoming)
            return self._add_version(bucket, key, blob=blob, size=incoming.size, etag=incoming.md5.hexdigest(),
                                     content_type=content_type, meta=meta)

    def copy(self, bucket: str, key: str, source: dict, content_type: str | None = None, meta: dict | None = None) -> dict:
        """A version's bytes as the key's newest version (the same blob: nothing is copied). With no
        content type and meta given, the source's."""
        if source["marker"]:
            raise NotFound()
        with self._transaction():
            self._check_room(bucket, source["size"])
            return self._add_version(bucket, key, blob=source["blob"], size=source["size"], etag=source["etag"],
                                     content_type=source["content_type"] if meta is None else content_type,
                                     meta=source["meta"] if meta is None else meta)

    def restore(self, bucket: str, key: str, vid: str) -> dict:
        """A version of a key back as its newest; the versions after it stay in its history"""
        source = self.get(bucket, key, vid)
        if source is None or source["marker"]:
            raise NotFound()
        return self.copy(bucket, key, source)

    def delete(self, bucket: str, key: str, vid: str | None = None) -> dict | None:
        """Without a version, a delete marker on top (what it answers), unless there's nothing to
        delete. With one, that version removed for good (what it was), and the one before it the
        newest again."""
        with self._transaction():
            if vid is None:
                latest = self.get(bucket, key)
                if latest is None or latest["marker"]:
                    return None
                return self._add_version(bucket, key, blob=None, size=0, etag="", content_type=None, meta={}, marker=True)
            found = self.get(bucket, key, vid)
            if found is None:
                return None
            self.conn.execute("DELETE FROM versions WHERE seq = ?", (found["seq"],))
            if found["latest"]:
                self.conn.execute(
                    "UPDATE versions SET latest = 1 WHERE seq = (SELECT MAX(seq) FROM versions WHERE bucket = ? AND key = ?)",
                    (bucket, key))
            self._prune_key(bucket, key)
            if found["blob"]:
                self._release({found["blob"]})
            return found

    def latest_from(self, bucket: str, start: str, inclusive: bool, limit: int) -> list[dict]:
        """Keys with an object (not deleted), from `start` on, in order"""
        rows = self.conn.execute(
            f"SELECT * FROM versions WHERE bucket = ? AND latest = 1 AND marker = 0 AND key {'>=' if inclusive else '>'} ? "
            "ORDER BY key LIMIT ?", (bucket, start, limit))
        return [_row(r) for r in rows]

    def versions_from(self, bucket: str, key: str, seq: int | None, limit: int) -> list[dict]:
        """Every version, by key and then newest first, from after `seq` of `key` (with none, from the
        key after it)"""
        if seq is None:
            rows = self.conn.execute("SELECT * FROM versions WHERE bucket = ? AND key > ? ORDER BY key, seq DESC LIMIT ?",
                                     (bucket, key, limit))
        else:
            rows = self.conn.execute(
                "SELECT * FROM versions WHERE bucket = ? AND (key > ? OR key = ? AND seq < ?) ORDER BY key, seq DESC LIMIT ?",
                (bucket, key, key, seq, limit))
        return [_row(r) for r in rows]

    def version_count(self, bucket: str, key: str) -> int:
        """How many versions of a key there are, deletions left out"""
        return self.conn.execute("SELECT COUNT(*) FROM versions WHERE bucket = ? AND key = ? AND marker = 0", (bucket, key)).fetchone()[0]

    def history(self, bucket: str, key: str) -> list[dict]:
        """A key's versions, newest first"""
        rows = self.conn.execute("SELECT * FROM versions WHERE bucket = ? AND key = ? ORDER BY seq DESC", (bucket, key))
        return [_row(r) for r in rows]

    # --- Multipart uploads ----------------------------------------------------------------------

    def start_upload(self, bucket: str, key: str, content_type: str | None, meta: dict) -> str:
        upload = secrets.token_hex(16)
        with self._transaction():
            self.conn.execute("INSERT INTO uploads (id, bucket, key, content_type, meta, created) VALUES (?, ?, ?, ?, ?, ?)",
                              (upload, bucket, key, content_type, json.dumps(meta), now_text()))
        return upload

    def upload(self, bucket: str, key: str, upload: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM uploads WHERE id = ? AND bucket = ? AND key = ?", (upload, bucket, key)).fetchone()
        return {**dict(row), "meta": json.loads(row["meta"])} if row else None

    def put_part(self, bucket: str, upload: str, number: int, incoming: Incoming) -> str:
        """One part; sending a number again replaces it. Its ETag."""
        with self._transaction():
            self._check_room(bucket, incoming.size)
            blob = self._keep_blob(incoming)
            before = self.conn.execute("SELECT blob FROM parts WHERE upload = ? AND number = ?", (upload, number)).fetchone()
            md5 = incoming.md5.hexdigest()
            self.conn.execute(
                "INSERT INTO parts (upload, number, blob, size, md5, created) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (upload, number) DO UPDATE SET blob = excluded.blob, size = excluded.size, md5 = excluded.md5, "
                "created = excluded.created", (upload, number, blob, incoming.size, md5, now_text()))
            if before and before["blob"] != blob:
                self._release({before["blob"]})
        return md5

    def parts(self, upload: str) -> dict[int, dict]:
        return {r["number"]: dict(r) for r in self.conn.execute("SELECT * FROM parts WHERE upload = ? ORDER BY number", (upload,))}

    def finish_upload(self, bucket: str, key: str, upload: dict, chosen: list[tuple[int, dict]]) -> dict:
        """The chosen parts, in order, joined into the key's newest version (outside the lock: it
        can be gigabytes). Its ETag is S3's: the MD5 of the parts' MD5s, and how many there were."""
        incoming = self.incoming()
        try:
            for _, part in chosen:
                with self.open_blob(part["blob"]) as source:
                    while data := source.read(CHUNK):
                        incoming.write(data)
            incoming.close()
            etag = hashlib.md5(b"".join(bytes.fromhex(p["md5"]) for _, p in chosen)).hexdigest() + f"-{len(chosen)}"
            with self._transaction():
                if self.upload(bucket, key, upload["id"]) is None:
                    raise NotFound()
                parts = self.parts(upload["id"]).values()
                # Its parts stop being counted, so only what joining them adds needs room
                self._check_room(bucket, incoming.size - sum(p["size"] for p in parts))
                blobs = {p["blob"] for p in parts}
                self.conn.execute("DELETE FROM parts WHERE upload = ?", (upload["id"],))
                self.conn.execute("DELETE FROM uploads WHERE id = ?", (upload["id"],))
                blob = self._keep_blob(incoming)
                found = self._add_version(bucket, key, blob=blob, size=incoming.size, etag=etag,
                                          content_type=upload["content_type"], meta=upload["meta"])
                self._release(blobs - {blob})
                return found
        finally:
            incoming.discard()

    def abort_upload(self, upload: str):
        with self._transaction():
            blobs = {p["blob"] for p in self.parts(upload).values()}
            self.conn.execute("DELETE FROM parts WHERE upload = ?", (upload,))
            self.conn.execute("DELETE FROM uploads WHERE id = ?", (upload,))
            self._release(blobs)

    # --- History kept, and tidying ------------------------------------------------------------

    def _prune_key(self, bucket: str, key: str, now: datetime | None = None):
        """What the bucket's settings say to keep of a key's history; called inside a transaction"""
        settings = self.bucket(bucket)
        if settings is None:
            return
        rows = self.history(bucket, key)
        if not rows:
            return
        cutoff = now_text((now or datetime.now(UTC)) - timedelta(days=settings["keep_days"])) if settings["keep_days"] else None
        gone, older = [], 0
        for newer, row in zip(rows, rows[1:]):
            # An older version is history from when the one after it was written
            if cutoff and newer["created"] < cutoff:
                gone.append(row)
            elif not row["marker"]:
                older += 1
                if older > settings["keep_versions"]:
                    gone.append(row)
        left = [r for r in rows if r not in gone]
        if len(left) == 1 and left[0]["marker"]:
            # A delete marker with nothing under it any more
            gone.append(left[0])
        for row in gone:
            self.conn.execute("DELETE FROM versions WHERE seq = ?", (row["seq"],))
        self._release({row["blob"] for row in gone if row["blob"]})

    def prune(self, bucket: str | None = None, now: datetime | None = None):
        """Every key with history in a bucket (or all of them) held to its settings"""
        query = "SELECT DISTINCT bucket, key FROM versions WHERE (latest = 0 OR marker = 1)"
        found = list(self.conn.execute(query + (" AND bucket = ?" if bucket else ""), (bucket,) if bucket else ()))
        for row in found:
            with self._transaction():
                self._prune_key(row["bucket"], row["key"], now)

    def _release(self, blobs: set[str]):
        """Blobs nothing has any more, into the trash"""
        for digest in blobs:
            if digest is None:
                continue
            used = self.conn.execute("SELECT 1 FROM versions WHERE blob = ? UNION ALL SELECT 1 FROM parts WHERE blob = ? LIMIT 1",
                                     (digest, digest)).fetchone()
            if used:
                continue
            source = self.blob_path(digest)
            if source.exists():
                trash = self._trash_path(digest)
                trash.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, trash)
                os.utime(trash)

    def tidy(self, now: float | None = None):
        """Old trash and unfinished uploads gone, tmp/ emptied of what's been there a day"""
        now = now or time.time()
        for folder, age in ((self.folder / "trash", TRASH_DAYS * 86400), (self.folder / "tmp", 86400)):
            if folder.is_dir():
                for path in folder.iterdir():
                    try:
                        if now - path.stat().st_mtime > age:
                            path.unlink()
                    except OSError:
                        pass
        cutoff = now_text(datetime.fromtimestamp(now, UTC) - timedelta(days=UPLOAD_DAYS))
        for row in list(self.conn.execute("SELECT id FROM uploads WHERE created < ?", (cutoff,))):
            self.abort_upload(row["id"])

    def repair(self):
        """At start: blobs the database needs brought back from the trash (a snapshot from before),
        and blobs nothing needs moved to it (written after the snapshot)"""
        with self.lock:
            needed = {r[0] for r in self.conn.execute("SELECT blob FROM versions WHERE blob IS NOT NULL UNION SELECT blob FROM parts")}
            for digest in needed:
                target, trash = self.blob_path(digest), self._trash_path(digest)
                if not target.exists() and trash.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(trash, target)
            blobs = self.folder / "blobs"
            if blobs.is_dir():
                for path in blobs.glob("*/*"):
                    if path.name not in needed:
                        self._release({path.name})

    def snapshot(self):
        """The database as it is now, in snapshot.sqlite, for backups"""
        partial = self.folder / "snapshot.sqlite.partial"
        partial.unlink(missing_ok=True)
        target = sqlite3.connect(partial)
        try:
            with self.lock:
                self.conn.backup(target)
        finally:
            target.close()
        os.replace(partial, self.folder / "snapshot.sqlite")


class _Transaction:
    """The store's lock, and one SQLite transaction: committed, or rolled back on an exception"""

    def __init__(self, store: Store):
        self.store = store
        self.outer = False

    def __enter__(self):
        self.store.lock.acquire()
        self.outer = not self.store.conn.in_transaction
        if self.outer:
            self.store.conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, kind, *_):
        try:
            if self.outer and self.store.conn.in_transaction:
                self.store.conn.execute("ROLLBACK" if kind else "COMMIT")
        finally:
            self.store.lock.release()


def _row(row) -> dict | None:
    if row is None:
        return None
    found = dict(row)
    found["meta"] = json.loads(found["meta"])
    found["marker"], found["latest"] = bool(found["marker"]), bool(found["latest"])
    return found
