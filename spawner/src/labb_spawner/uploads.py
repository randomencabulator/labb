"""Files people upload to an app through its chat: too big (or not text) for the model's context, they go
to the app's data folder, /data/uploads/<name> in its container, where its server can read them, and
the chat's model reads parts of them, or copies one into the app's files.

The data folder is the app's own: the app may have put links in it. Everything here goes through file
descriptors opened with O_NOFOLLOW from the folder the spawner made (appdata.ensure_data), so a link
named uploads, or one in place of a file, is refused rather than followed out of it."""

import asyncio
import errno
import os
import re
import stat
import uuid
import zipfile
from datetime import datetime, timezone

from fastapi import HTTPException

from labb_spawner import appdata, limits, sources

MB = 1024 * 1024
MAX_UPLOAD = int(os.getenv("APP_UPLOAD_MB", "512")) * MB
FOLDER = "uploads"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+,=@-]{0,199}")
# What peek reads of a text file at most, and shows of a line
PEEK_LINES = 400
LINE_CHARS = 2000
# A text file up to this size has its lines counted
COUNT_BYTES = 50 * MB
ZIP_LISTED = 200
# What a few kinds of file start with
MAGIC = [(b"PK\x03\x04", "zip archive"), (b"%PDF", "PDF"), (b"\x89PNG", "PNG image"), (b"\xff\xd8\xff", "JPEG image"),
         (b"GIF8", "GIF image"), (b"\x1f\x8b", "gzip archive"), (b"SQLite format 3\x00", "SQLite database"),
         (b"RIFF", "RIFF (WebP, WAV, AVI)"), (b"\x00\x00\x00", "MP4/MOV video or other binary"), (b"OggS", "Ogg audio"),
         (b"ID3", "MP3 audio"), (b"wOF", "web font"), (b"7z\xbc\xaf", "7z archive")]
NOFOLLOW = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def clean_name(name: str) -> str:
    """The file's own name, as it may be kept: no folders, nothing hidden"""
    name = os.path.basename(name.replace("\\", "/")).strip()
    if not NAME.fullmatch(name) or name in (".", ".."):
        raise HTTPException(400, "A file's name may have letters, digits, spaces and . _ - ( ) + , = @, and starts with a letter or digit")
    return name


def _folder(app_id: str) -> int:
    """The uploads folder, made if it isn't there, as a descriptor; never a link"""
    data = os.open(appdata.ensure_data(app_id), os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW)
    try:
        try:
            os.mkdir(FOLDER, 0o700, dir_fd=data)
            if os.geteuid() == 0:
                os.chown(FOLDER, appdata.APP_UID, appdata.APP_UID, dir_fd=data, follow_symlinks=False)
            else:
                os.chmod(FOLDER, 0o777, dir_fd=data, follow_symlinks=False)
        except FileExistsError:
            pass
        try:
            return os.open(FOLDER, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW, dir_fd=data)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise HTTPException(409, "The app's /data/uploads isn't a folder: the app put something else there")
            raise
    finally:
        os.close(data)


def _open(app_id: str, name: str) -> int:
    """One upload, to read; 404 for a link or anything that isn't a file"""
    folder = _folder(app_id)
    try:
        fd = os.open(clean_name(name), os.O_RDONLY | NOFOLLOW, dir_fd=folder)
    except OSError:
        raise HTTPException(404, f"No upload {name!r}")
    finally:
        os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise HTTPException(404, f"No upload {name!r}")
    return fd


def room(app_id: str) -> int:
    """How big an upload may be now: the upload limit, or what's left of the app's data"""
    return max(0, min(limits.get("app_upload_mb"), limits.get("app_data_mb") - appdata.data_size(app_id)))


async def receive(app_id: str, name: str, chunks) -> dict:
    """The body, as it comes, kept as /data/uploads/<name> (one there already is replaced). Written first to
    the spawner's own folder, then moved in: the app never sees half a file."""
    name = clean_name(name)
    most = room(app_id)
    incoming = sources.DATA / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    temporary, size = incoming / f"{uuid.uuid4().hex}.upload", 0
    try:
        with open(temporary, "wb") as out:
            async for chunk in chunks:
                size += len(chunk)
                if size > most:
                    raise HTTPException(413, f"It's more than {most // MB:,} MB, the most this app can take now (Settings → "
                                             f"Limits → Apps: upload size {limits.get('app_upload_mb') // MB:,} MB, data per "
                                             f"app {limits.get('app_data_mb') // MB:,} MB, of which the app uses "
                                             f"{appdata.data_size(app_id) // MB:,} MB)")
                await asyncio.to_thread(out.write, chunk)
        if os.geteuid() == 0:
            os.chown(temporary, appdata.APP_UID, appdata.APP_UID)
        temporary.chmod(0o600 if os.geteuid() == 0 else 0o666)
        folder = _folder(app_id)
        try:
            # Replaces a link of that name itself, never what it points at
            os.replace(temporary, name, dst_dir_fd=folder)
        finally:
            os.close(folder)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return {"name": name, "path": f"/data/{FOLDER}/{name}", "size": size}


def listed(app_id: str) -> list[dict]:
    folder = _folder(app_id)
    try:
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    found.append({"name": entry.name, "path": f"/data/{FOLDER}/{entry.name}", "size": info.st_size,
                                  "at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds")})
        return sorted(found, key=lambda f: f["name"])
    finally:
        os.close(folder)


def kind_of(head: bytes) -> str | None:
    """What a file is, from how it starts: a kind of binary, or None for text"""
    if b"\x00" in head[:8192]:
        for magic, what in MAGIC:
            if head.startswith(magic):
                return what
        return "binary"
    for magic, what in MAGIC:
        if head.startswith(magic) and magic not in (b"\x00\x00\x00", b"ID3"):
            return what
    try:
        head[:8192].decode("utf-8")
    except UnicodeDecodeError as e:
        # Cut in the middle of a character at the end is still text
        if e.start < len(head[:8192]) - 4:
            return "binary"
    return None


def peek(app_id: str, name: str, start_line: int = 1, end_line: int = 0) -> dict:
    """What the model sees of an upload: a text file's lines (start_line to end_line, at most PEEK_LINES),
    an archive's list of files, or what kind of file it is"""
    fd = _open(app_id, name)
    with os.fdopen(fd, "rb") as file:
        size = os.fstat(file.fileno()).st_size
        head = file.read(8192)
        found = {"name": clean_name(name), "path": f"/data/{FOLDER}/{clean_name(name)}", "size": size}
        kind = kind_of(head)
        if kind:
            found["kind"] = kind
            if kind == "zip archive":
                file.seek(0)
                try:
                    with zipfile.ZipFile(file) as archive:
                        members = archive.infolist()
                        found["files"] = [{"name": m.filename, "size": m.file_size} for m in members[:ZIP_LISTED]]
                        found["file_count"] = len(members)
                except zipfile.BadZipFile:
                    pass
            return found
        file.seek(0)
        start_line = max(1, start_line)
        end_line = end_line if end_line >= start_line else start_line + 99
        end_line = min(end_line, start_line + PEEK_LINES - 1)
        lines, number = [], 0
        for number, raw in enumerate(file, 1):
            if start_line <= number <= end_line:
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                lines.append(text if len(text) <= LINE_CHARS else text[:LINE_CHARS] + " … (line cut)")
            elif number > end_line and size > COUNT_BYTES:
                number = 0
                break
        found.update(kind="text", start_line=start_line, lines=lines)
        if number:
            found["total_lines"] = number
        return found


def copy_to_source(app_id: str, name: str, to: str) -> dict:
    """An upload copied into the app's files (an image for its page, data it ships with), within the limits
    on its files"""
    path = sources.inside(app_id, to)
    fd = _open(app_id, name)
    with os.fdopen(fd, "rb") as file:
        size = os.fstat(file.fileno()).st_size
        if size > limits.get("app_file_mb"):
            raise HTTPException(413, f"It's {size / 1_000_000:.1f} MB, and one of an app's files can be "
                                     f"{limits.get('app_file_mb') // 1_000_000} MB at most (Settings → Limits → Apps: file "
                                     "size): keep it in /data, where the app's server can read it")
        existing = sources.files(app_id)
        relative = path.relative_to(sources.source(app_id)).as_posix()
        before = next((f["size"] for f in existing if f["path"] == relative), None)
        if before is None and len(existing) >= limits.get("app_files"):
            raise HTTPException(413, f"An app can have {limits.get('app_files')} files at most")
        if sum(f["size"] for f in existing) - (before or 0) + size > limits.get("app_source_mb"):
            raise HTTPException(413, f"An app's files can be {limits.get('app_source_mb') // 1_000_000} MB in all")
        if path.is_dir():
            raise HTTPException(400, f"{to} is a folder")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as out:
            while chunk := file.read(1024 * 1024):
                out.write(chunk)
    return {"path": relative, "size": size}


def delete(app_id: str, name: str):
    folder = _folder(app_id)
    try:
        os.unlink(clean_name(name), dir_fd=folder)
    except FileNotFoundError:
        raise HTTPException(404, f"No upload {name!r}")
    finally:
        os.close(folder)
