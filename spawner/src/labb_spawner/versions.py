"""Each app's files under version control: a git repository of their own (Dulwich: git in Python,
no git program needed), kept next to them (SPAWNER_DATA/apps/<id>/git, bare), so a build never
sees it. A version (a commit) is saved at the end of each chat reply that changed files (labb asks,
with what was asked as its message), at each build from the app's page ("Build 3"), when the app
is made or updated from GitHub, and only when the files changed. The history is a plain git one: it
can be cloned out of the folder with any git, and `pack_source` gives the files with it as a .git.

Moving through it is undo and redo: `go_to` puts the files as they were in a version and makes it
the current one (`main`), without adding a commit, and remembers the newer ones (`refs/labb/tip`)
to go forward to again. A change saved while back starts from there: the newer ones are set aside
(`refs/labb/aside/…`), still listed and still there to go to. `refs/labb/pushed` is the version last
pushed to GitHub, so `unpushed` is what a push takes, as one commit. Files are only ever written
inside the app's folder.
"""

import io
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from dulwich.index import build_index_from_tree
from dulwich.objects import Blob, Commit, Tree
from dulwich.patch import write_tree_diff
from dulwich.repo import Repo

from labb_spawner import sources

AUTHOR = b"labb <labb@labb.local>"
BRANCH = b"refs/heads/main"
# The newest version of the line, while the files are at an older one
TIP = b"refs/labb/tip"
# Lines set aside by a change saved while back, by when
ASIDE = b"refs/labb/aside/"
# The version last pushed to GitHub
PUSHED = b"refs/labb/pushed"
MAX_ASIDE = 20
MAX_DIFF = 200_000
MAX_VERSIONS = 200

_locks: dict[str, threading.Lock] = {}
_locks_lock = threading.Lock()


def _lock(app_id: str) -> threading.Lock:
    with _locks_lock:
        return _locks.setdefault(app_id, threading.Lock())


def _path(app_id: str) -> Path:
    return sources.folder(app_id) / "git"


def _repo(app_id: str) -> Repo:
    path = _path(app_id)
    if not (path / "HEAD").exists():
        path.mkdir(parents=True, exist_ok=True)
        repo = Repo.init_bare(str(path))
        repo.refs.set_symbolic_ref(b"HEAD", BRANCH)
        return repo
    return Repo(str(path))


def _head(repo: Repo) -> bytes | None:
    try:
        return repo.refs[BRANCH]
    except KeyError:
        return None


def _tree_of(repo: Repo, folder: Path) -> bytes:
    """The folder as a git tree (its files' contents stored), links and empty folders left out"""
    tree = Tree()
    for entry in sorted(folder.iterdir()):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            sub = _tree_of(repo, entry)
            if repo[sub].items():
                tree.add(entry.name.encode(), stat.S_IFDIR, sub)
        elif entry.is_file():
            blob = Blob.from_string(entry.read_bytes())
            repo.object_store.add_object(blob)
            mode = 0o100755 if entry.stat().st_mode & 0o111 else 0o100644
            tree.add(entry.name.encode(), mode, blob.id)
    repo.object_store.add_object(tree)
    return tree.id


def _work_tree(app_id: str, repo: Repo) -> bytes:
    root = sources.source(app_id)
    return _tree_of(repo, root) if root.is_dir() else Tree().id


def _ref(repo: Repo, name: bytes) -> bytes | None:
    try:
        return repo.refs[name]
    except KeyError:
        return None


def _drop(repo: Repo, name: bytes):
    try:
        repo.refs.remove_if_equals(name, None)
    except KeyError:
        pass


def _set_aside(repo: Repo, tip: bytes):
    """A line of versions put aside, to go back to: under when it was, the oldest dropped past MAX_ASIDE"""
    repo.refs[ASIDE + f"{time.time_ns()}-{tip.decode()[:8]}".encode()] = tip
    names = sorted(name for name in repo.refs.keys() if name.startswith(ASIDE))
    for name in names[:-MAX_ASIDE]:
        _drop(repo, name)


def save(app_id: str, message: str) -> str | None:
    """A version of the app's files as they are now; None if they're as the current one. Saved while
    back in the history, it starts from there and the newer versions are set aside."""
    if not sources.source(app_id).is_dir():
        return None
    with _lock(app_id):
        repo = _repo(app_id)
        tree = _work_tree(app_id, repo)
        head = _head(repo)
        # Nothing changed; or nothing at all, for a first version
        if (head is not None and repo[head].tree == tree) or (head is None and not repo[tree].items()):
            return None
        commit = Commit()
        commit.tree = tree
        commit.parents = [head] if head is not None else []
        commit.author = commit.committer = AUTHOR
        commit.author_time = commit.commit_time = int(time.time())
        commit.author_timezone = commit.commit_timezone = 0
        commit.message = message.encode()
        repo.object_store.add_object(commit)
        if (tip := _ref(repo, TIP)) is not None:
            _set_aside(repo, tip)
            _drop(repo, TIP)
        repo.refs[BRANCH] = commit.id
        return commit.id.decode()


def _changed(repo: Repo, old_tree: bytes | None, new_tree: bytes) -> list[str]:
    from dulwich.diff_tree import tree_changes
    # A deleted file has no new side, an added one no old side
    side = lambda change: change.new if change.new is not None and change.new.path else change.old
    return sorted({side(c).path.decode() for c in tree_changes(repo.object_store, old_tree, new_tree)})


def _line(repo: Repo, start: bytes | None, stop: set[bytes] = frozenset(), limit: int = MAX_VERSIONS) -> list[bytes]:
    """Versions from `start` back, by first parents, until one in `stop` (left out)"""
    found = []
    while start is not None and start not in stop and len(found) < limit:
        found.append(start)
        parents = repo[start].parents
        start = parents[0] if parents else None
    return found


def _described(repo: Repo, version: bytes) -> dict:
    commit = repo[version]
    parent = commit.parents[0] if commit.parents else None
    subject, _, rest = commit.message.decode("utf-8", "replace").strip().partition("\n")
    return {"id": version.decode(), "message": subject.strip(), "details": rest.strip(),
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(commit.commit_time)),
            "files": _changed(repo, repo[parent].tree if parent else None, commit.tree)}


def history(app_id: str) -> dict:
    """The versions, newest first, with the current one (where the files are: `current`) and the ones
    after it (`ahead`, to go forward to); the lines set aside (`aside`, each its versions that aren't
    in the history any more, newest first); the last one pushed to GitHub; and the files changed since
    the current one (`unsaved`)"""
    with _lock(app_id):
        repo = _repo(app_id)
        head = _head(repo)
        tip = _ref(repo, TIP) or head
        line = _line(repo, tip)
        ahead = set(line[:line.index(head)]) if head in line else set()
        pushed = _ref(repo, PUSHED)
        found = [{**_described(repo, v), "current": v == head, "ahead": v in ahead} for v in line]
        on_line = set(line)
        aside = []
        for name in sorted((n for n in repo.refs.keys() if n.startswith(ASIDE)), reverse=True):
            own = _line(repo, repo.refs[name], on_line, limit=50)
            if own:
                aside.append({"versions": [_described(repo, v) for v in own]})
        unsaved = []
        if head is not None:
            unsaved = _changed(repo, repo[head].tree, _work_tree(app_id, repo))
        return {"versions": found, "aside": aside, "current": head.decode() if head else None,
                "pushed": pushed.decode() if pushed else None, "unsaved": unsaved}


def _commit(repo: Repo, version: str):
    try:
        found = repo[version.encode()]
    except (KeyError, ValueError):
        found = None
    if not isinstance(found, Commit):
        raise KeyError(version)
    return found


def _diff(repo: Repo, old_tree: bytes | None, new_tree: bytes) -> str:
    out = io.BytesIO()
    write_tree_diff(out, repo.object_store, old_tree, new_tree)
    text = out.getvalue().decode("utf-8", "replace")
    return text if len(text) <= MAX_DIFF else text[:MAX_DIFF] + f"\n… ({len(text) - MAX_DIFF:,} more characters not shown)\n"


def diff(app_id: str, version: str) -> str:
    """What a version changed, from the one before it"""
    with _lock(app_id):
        repo = _repo(app_id)
        commit = _commit(repo, version)
        parent = commit.parents[0] if commit.parents else None
        return _diff(repo, repo[parent].tree if parent else None, commit.tree)


def unsaved_diff(app_id: str) -> str:
    """What changed in the files since the last version (not built since)"""
    with _lock(app_id):
        repo = _repo(app_id)
        head = _head(repo)
        return _diff(repo, repo[head].tree if head else None, _work_tree(app_id, repo))


def _files_of(repo: Repo, tree_id: bytes, prefix: str = "") -> dict[str, bytes]:
    found = {}
    for entry in repo[tree_id].items():
        name = prefix + entry.path.decode()
        if stat.S_ISDIR(entry.mode):
            found.update(_files_of(repo, entry.sha, name + "/"))
        else:
            found[name] = repo[entry.sha].data
    return found


def _put_files(app_id: str, repo: Repo, tree: bytes):
    """The app's files as the tree has them: files it hasn't go, and folders left empty"""
    wanted = _files_of(repo, tree)
    root = sources.source(app_id)
    for f in sources.files(app_id):
        if f["path"] not in wanted:
            sources.inside(app_id, f["path"]).unlink()
    for path, data in wanted.items():
        target = sources.inside(app_id, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
    for folder in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def go_to(app_id: str, version: str) -> dict:
    """The files as they were in `version`, which becomes the current one: back in the history (the
    newer ones kept to go forward to), forward again, or to one set aside (whose line becomes the
    history, and the one that was is set aside). Changes not saved yet are saved first, so nothing is
    lost. Gives what was saved first (`saved`, or None)."""
    saved = save(app_id, "Changes not saved yet, kept before moving in the history")
    with _lock(app_id):
        repo = _repo(app_id)
        wanted = _commit(repo, version).id
        head = _head(repo)
        tip = _ref(repo, TIP) or head
        if wanted not in _line(repo, tip):
            # One set aside: its line becomes the history
            found = None
            for name in repo.refs.keys():
                if name.startswith(ASIDE) and wanted in _line(repo, repo.refs[name]):
                    found = name
                    break
            if found is None:
                raise KeyError(version)
            new_tip = repo.refs[found]
            _drop(repo, found)
            if tip is not None:
                _set_aside(repo, tip)
            tip = new_tip
        _put_files(app_id, repo, repo[wanted].tree)
        repo.refs[BRANCH] = wanted
        if wanted == tip:
            _drop(repo, TIP)
        else:
            repo.refs[TIP] = tip
    return {"saved": saved}


def restore(app_id: str, version: str) -> str | None:
    """`go_to`, for callers from before it: the current version's id"""
    go_to(app_id, version)
    with _lock(app_id):
        return _head(_repo(app_id)).decode()


def mark_pushed(app_id: str, version: str):
    """`version` is what GitHub has now: a push took it (and the ones before it)"""
    with _lock(app_id):
        repo = _repo(app_id)
        repo.refs[PUSHED] = _commit(repo, version).id


def unpushed(app_id: str) -> dict:
    """What a push takes: the versions since the last one pushed (or since where the history meets it,
    after going back past it), up to the current one, oldest first, all of them when none was pushed;
    and the files changed since the current one"""
    with _lock(app_id):
        repo = _repo(app_id)
        head = _head(repo)
        pushed = _ref(repo, PUSHED)
        line = _line(repo, head, set(_line(repo, pushed, limit=10_000)) if pushed else set())
        unsaved = _changed(repo, repo[head].tree, _work_tree(app_id, repo)) if head is not None else []
        return {"versions": [_described(repo, v) for v in reversed(line)], "pushed": pushed.decode() if pushed else None,
                "unsaved": unsaved}


def unpushed_diff(app_id: str) -> str:
    """The files now against the version last pushed: what a push changes on GitHub, as one diff"""
    with _lock(app_id):
        repo = _repo(app_id)
        pushed = _ref(repo, PUSHED)
        return _diff(repo, repo[pushed].tree if pushed else None, _work_tree(app_id, repo))


def pack_files(app_id: str, out, name: str):
    """The app's files as they are now, in a folder `name`, as a zip written to `out` as it's made
    (one file at a time: an app's files can be far bigger than the spawner's memory)"""
    root = sources.source(app_id)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for f in sources.files(app_id):
            archive.write(root / f["path"], f"{name}/{f['path']}")


def pack_source(app_id: str, out, name: str):
    """The app's files as they are now, in a folder `name` with their history as its .git (a
    working copy, not bare: changes not built yet show in `git status`), as a zip written to `out`"""
    with tempfile.TemporaryDirectory(prefix="labb-source-") as folder:
        work = Path(folder) / "work"
        with _lock(app_id):
            head = _head(_repo(app_id))
            shutil.copytree(_path(app_id), work / ".git")
            root = sources.source(app_id)
            listed = sources.files(app_id)
            # The files from the last version first, for the index, then the ones there are now
            repo = Repo(str(work))
            config = repo.get_config()
            config.set((b"core",), b"bare", False)
            config.write_to_path()
            if head is not None:
                build_index_from_tree(str(work), repo.index_path(), repo.object_store, repo[head].tree)
                for entry in work.iterdir():
                    if entry.name != ".git":
                        shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
            for f in listed:
                target = work / f["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / f["path"], target)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            # Folders too: git needs its empty ones (refs/tags, …)
            for path in sorted(work.rglob("*")):
                if not path.is_symlink():
                    archive.write(path, f"{name}/{path.relative_to(work).as_posix()}")
