"""Apps from GitHub: a repository imported as an app (its own Dockerfile builds and runs it, see the
spawner's sources.make_from_archive), changed here (its page, its chat), and given back to GitHub as
pull requests. Never anything else: labb only ever writes branches named labb/…, and never the
repository's default branch or the branch the app came from (`writable`).

- Each person's GitHub token (a fine-grained personal access token: Contents and Pull requests,
  read and write) is kept encrypted in `github_tokens`, and only ever sent to api.github.com. The
  spawner never sees it: labb fetches the repository's archive and hands it over.
- `app_github` keeps what each app came from: the repository, its base branch and the commit the
  files started from (`base_sha`), and `synced`: what GitHub has of them as far as labb knows (path:
  [blob sha, mode]), from the import or the last push. The app's files that differ from it are
  its changes not on GitHub yet.
- A pull request is one branch, labb/<app>-<6 hex>, made from `base_sha`; pushing again while it's
  open adds a commit to it (only if nobody else pushed there). Once it's merged or closed, the next
  one gets a new branch. "Update from GitHub" takes the base branch's latest commit, when there's
  nothing unpushed and no pull request open.
- An app made here can be given a private repository of its own instead (`create_repo`, `own` in
  `app_github`): labb makes it with the person's token and pushes the app's files to its default
  branch, and keeps pushing there (`push`, by hand or after each good build with `auto_push`), only
  ever as a fast-forward of what labb pushed last. If something else was pushed there meanwhile, labb
  stops: "Update from GitHub" takes it when nothing here is unpushed, else a pull request carries the
  app's changes as for an imported app.
- An app made here can also be connected to a repository the person has already (`connect_repo`). An
  empty one, or one with only what GitHub puts in a new repository (a README, a LICENSE, a .gitignore),
  becomes its own as above (those files are taken into the app first, so nothing on GitHub is lost);
  one with code of its own is linked as an imported app is, and the app's files go back as a pull request.
- labb calls GitHub with the token the person gave it for apps, else with their GitHub account
  connected in Settings → Integrations (its `repo` scope covers all of the above).
"""

import hashlib
import json
import re
import secrets as random
import tarfile
import tempfile
import threading
import time
import zipfile
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from labb import db
from labb.chats import conn, lock
from labb.connections import AppError
from labb.server import app_tools, apps
from labb.server import connections as integrations
from labb.server.auth_routes import current_user
from labb.server.studio import secrets

API = "https://api.github.com"
# A branch labb may write: only these, ever
PREFIX = "labb/"
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
# A new repository's name (GitHub's own rule, near enough)
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
# The most changed files one push sends (each is a request to GitHub)
MAX_CHANGED = 300
# The most files a new repository's first push sends
MAX_FIRST = 1000
MAX_TITLE = 200
MAX_BODY = 20_000
# What GitHub may put in a new repository: connecting an app to a repository with only these makes it its own
STARTER = re.compile(r"^(README|LICENSE|LICENCE|COPYING)(\.[A-Za-z0-9]+)?$|^\.gitignore$|^\.gitattributes$", re.IGNORECASE)
MAX_STARTER = 200_000
# labb's own files in an imported app: how labb runs it (written by run setup), never pushed, never
# counted as a change, and never taken as a removal. Only these: the rest of .labb/ is the project's own
# (labb's per-project notes and settings), which a repository may keep and change like any file
OWN = (".labb/Dockerfile", ".labb/Caddyfile")


def _ours(path: str) -> bool:
    return path in OWN

with lock, conn:
    conn.execute("CREATE TABLE IF NOT EXISTS github_tokens (user_id TEXT PRIMARY KEY, token TEXT NOT NULL, "
                 "login TEXT NOT NULL, created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_github (app_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, repo TEXT NOT NULL, "
        "base_branch TEXT NOT NULL, base_sha TEXT NOT NULL, synced TEXT NOT NULL, branch TEXT, pr_number INTEGER, "
        "pr_url TEXT, pushed_sha TEXT, updated_at TEXT NOT NULL)"
    )
    # A repository labb made for an app made here (pushed to its default branch), and whether each good
    # build is pushed by itself
    db.add_column(conn, "app_github", "own", "INTEGER NOT NULL DEFAULT 0")
    db.add_column(conn, "app_github", "auto_push", "INTEGER NOT NULL DEFAULT 0")

# Calls to GitHub (tests replace its transport)
http = httpx.Client(base_url=API, timeout=60, follow_redirects=True,
                    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})


class GitHubError(ValueError):
    """What GitHub (or labb, on its behalf) refused, said for the person"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- Tokens --------------------------------------------------------------------------------

def _given_token(user_id: str) -> str | None:
    with lock:
        row = conn.execute("SELECT token FROM github_tokens WHERE user_id = ?", (user_id,)).fetchone()
    return secrets.fernet().decrypt(row[0].encode()).decode() if row else None


def via(user_id: str) -> str | None:
    """How labb reaches the person's GitHub: "token" (one they gave it for apps), "integration" (their
    account connected in Settings → Integrations), or None"""
    with lock:
        if conn.execute("SELECT 1 FROM github_tokens WHERE user_id = ?", (user_id,)).fetchone():
            return "token"
    return "integration" if integrations.account_of(user_id, "github") else None


def token_of(user_id: str) -> str | None:
    if token := _given_token(user_id):
        return token
    if integrations.account_of(user_id, "github"):
        try:
            return integrations.token(user_id, "github")
        except AppError:
            return None
    return None


def login_of(user_id: str) -> str | None:
    with lock:
        row = conn.execute("SELECT login FROM github_tokens WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else integrations.account_of(user_id, "github")


def call(token: str, method: str, path: str, allow: tuple[int, ...] = (), **kwargs) -> httpx.Response:
    """GitHub's answer; what it refuses (but the statuses in `allow`) as GitHubError"""
    try:
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}
        response = http.request(method, path, headers=headers, **kwargs)
    except httpx.HTTPError as e:
        raise GitHubError(f"Couldn't reach GitHub: {e}")
    if response.status_code in allow:
        return response
    if response.status_code == 401:
        raise GitHubError("GitHub didn't take labb's access: the token may have expired or been revoked. Give labb a new "
                          "token, or connect GitHub again in Settings → Integrations")
    if response.status_code >= 400:
        try:
            message = response.json().get("message", response.text)
        except ValueError:
            message = response.text
        if response.status_code in (403, 404) and path == "/user/repos":
            message += (" (making a repository needs a token for All repositories, with Administration and Contents: "
                        "read and write)")
        elif response.status_code in (403, 404) and method != "GET":
            message += " (the token needs Contents and Pull requests: read and write, on this repository)"
        raise GitHubError(f"GitHub said {response.status_code}: {str(message)[:500]}")
    return response


def save_token(user_id: str, token: str) -> str:
    token = token.strip()
    if not token or len(token) > 400 or any(c.isspace() for c in token):
        raise GitHubError("That isn't a GitHub token")
    login = call(token, "GET", "/user").json()["login"]
    sealed = secrets.fernet().encrypt(token.encode()).decode()
    with lock, conn:
        conn.execute("DELETE FROM github_tokens WHERE user_id = ?", (user_id,))
        conn.execute("INSERT INTO github_tokens (user_id, token, login, created_at) VALUES (?, ?, ?, ?)",
                     (user_id, sealed, login, _now()))
    return login


def forget_token(user_id: str):
    with lock, conn:
        conn.execute("DELETE FROM github_tokens WHERE user_id = ?", (user_id,))


def _token(user_id: str) -> str:
    token = token_of(user_id)
    if not token:
        raise GitHubError("labb has no GitHub token of yours yet: connect GitHub in Settings → Integrations, "
                          "or give labb a token on the app's GitHub tab")
    return token


# --- What an app came from -------------------------------------------------------------------

COLUMNS = ("app_id, user_id, repo, base_branch, base_sha, synced, branch, pr_number, pr_url, pushed_sha, updated_at, "
           "own, auto_push")


def link_of(app_id: str, user_id: str) -> dict | None:
    with lock:
        row = conn.execute(f"SELECT {COLUMNS} FROM app_github WHERE app_id = ? AND user_id = ?", (app_id, user_id)).fetchone()
    if row is None:
        return None
    found = dict(zip([c.strip() for c in COLUMNS.split(",")], row))
    found["synced"] = json.loads(found["synced"])
    found["own"], found["auto_push"] = bool(found["own"]), bool(found["auto_push"])
    return found


def _update_link(app_id: str, **fields):
    if "synced" in fields:
        fields["synced"] = json.dumps(fields["synced"])
    fields["updated_at"] = _now()
    with lock, conn:
        conn.execute(f"UPDATE app_github SET {', '.join(f'{k} = ?' for k in fields)} WHERE app_id = ?", (*fields.values(), app_id))


def forget_app(app_id: str):
    with lock, conn:
        conn.execute("DELETE FROM app_github WHERE app_id = ?", (app_id,))


def blob_sha(data: bytes) -> str:
    """Git's id for a file's content"""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _blob_sha_of(given, size: int) -> str:
    """blob_sha of a file read a piece at a time: an app's files can be far bigger than labb's memory"""
    digest = hashlib.sha1(b"blob %d\0" % size)
    while chunk := given.read(1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


def _archive_files(path: Path) -> dict[str, list]:
    """What labb takes of a repository's .tar.gz (a file), as the spawner does (plain files, none of
    .git, none of labb's own .labb/): path: [blob sha, mode]"""
    found = {}
    with tarfile.open(name=str(path), mode="r:gz") as archive:
        for member in archive:
            parts = member.name.strip("/").split("/")[1:]
            if not parts or not member.isfile() or parts[0] == ".git" or any(p in ("", ".", "..") for p in parts):
                continue
            if _ours("/".join(parts)):
                continue
            with archive.extractfile(member) as given:
                found["/".join(parts)] = [_blob_sha_of(given, member.size), "100755" if member.mode & 0o111 else "100644"]
    return found


def _spawner_download(app_id: str, user_id: str, target: Path):
    """The app's files (without their history), as the spawner zips them, written to `target` as they come"""
    if not apps.SPAWNER_URL:
        raise GitHubError("This server can't run apps (SPAWNER_URL isn't set)")
    headers = {"Authorization": f"Bearer {key}"} if (key := apps.token()) else {}
    params = {"owner": user_id, "name": "app", "history": "false"}
    try:
        with httpx.stream("GET", f"{apps.SPAWNER_URL}/apps/{app_id}/source/download", params=params, headers=headers,
                          timeout=httpx.Timeout(600, connect=10)) as response:
            if response.status_code >= 400:
                raise GitHubError(f"The spawner couldn't give the app's files ({response.status_code}): {response.read()[:300]!r}")
            with open(target, "wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    out.write(chunk)
    except httpx.HTTPError as e:
        raise GitHubError(f"Couldn't reach the spawner: {e}")


class AppFiles:
    """The app's files as they are now, from the spawner's zip of them in a file of labb's own: `index`
    is path: [blob sha, mode], and `read(path)` one file's content (only what a push sends)"""

    def __init__(self, app_id: str, user_id: str):
        self.folder = tempfile.TemporaryDirectory(prefix="labb-app-files-")
        zipped = Path(self.folder.name) / "app.zip"
        _spawner_download(app_id, user_id, zipped)
        self.archive = zipfile.ZipFile(zipped)
        self.names: dict[str, zipfile.ZipInfo] = {}
        self.index: dict[str, list] = {}
        for info in self.archive.infolist():
            path = info.filename.split("/", 1)[1] if "/" in info.filename else ""
            if not path or info.is_dir() or path == ".git" or path.startswith(".git/") or _ours(path):
                continue
            with self.archive.open(info) as given:
                self.index[path] = [_blob_sha_of(given, info.file_size),
                                    "100755" if (info.external_attr >> 16) & 0o111 else "100644"]
            self.names[path] = info

    def read(self, path: str) -> bytes:
        return self.archive.read(self.names[path])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.archive.close()
        self.folder.cleanup()


def _tree_files(token: str, repo: str, commit: str) -> dict[str, list]:
    """A commit's files as labb takes them (plain files: no links, no submodules): path: [blob sha, mode]"""
    tree = call(token, "GET", f"/repos/{repo}/git/commits/{commit}").json()["tree"]["sha"]
    listed = call(token, "GET", f"/repos/{repo}/git/trees/{tree}", params={"recursive": "1"}).json()
    if listed.get("truncated"):
        raise GitHubError("GitHub's list of its files was cut short: the repository is too big for labb")
    return {e["path"]: [e["sha"], e["mode"]] for e in listed["tree"]
            if e["type"] == "blob" and e["mode"] in ("100644", "100755") and not e["path"].startswith(".git/")
            and not _ours(e["path"])}


def changes(synced: dict, now: dict) -> dict:
    """What differs from GitHub's (both path: [blob sha, mode]): {"added", "changed", "removed"} paths"""
    return {"added": sorted(p for p in now if p not in synced),
            "changed": sorted(p for p in now if p in synced and now[p] != list(synced[p])),
            "removed": sorted(p for p in synced if p not in now)}


def _repo(repo: str) -> str:
    repo = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not REPO.match(repo):
        raise GitHubError("A repository is owner/name, e.g. octocat/hello-world")
    return repo


def _archive(token: str, repo: str, sha: str, target: Path):
    """GitHub's .tar.gz of the repository at `sha`, written to `target` as it comes (it can be big)"""
    try:
        with http.stream("GET", f"/repos/{repo}/tarball/{sha}", headers={"Authorization": f"Bearer {token}"},
                         timeout=httpx.Timeout(900, connect=30)) as response:
            if response.status_code >= 400:
                raise GitHubError(f"GitHub said {response.status_code} to downloading {repo}")
            with open(target, "wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    out.write(chunk)
    except httpx.HTTPError as e:
        raise GitHubError(f"Couldn't download it from GitHub: {e}")


def _send(method: str, path: str, user_id: str, archive: Path, **params) -> dict:
    """An archive streamed to the spawner from its file"""
    with open(archive, "rb") as given:
        return app_tools.call(method, path, user_id, timeout=1800, content=given, params=params).json()


def import_repo(user_id: str, repo: str, branch: str | None = None, name: str | None = None) -> dict:
    """A new app from the repository's branch (its default one if not said)"""
    token, repo = _token(user_id), _repo(repo)
    about = call(token, "GET", f"/repos/{repo}").json()
    branch = (branch or "").strip() or about["default_branch"]
    if not BRANCH.match(branch):
        raise GitHubError("That isn't a branch name")
    sha = call(token, "GET", f"/repos/{repo}/commits/{branch}", headers={"Accept": "application/vnd.github.sha"}).text.strip()
    with tempfile.TemporaryDirectory(prefix="labb-import-") as folder:
        archive = Path(folder) / "repo.tar.gz"
        _archive(token, repo, sha, archive)
        try:
            synced = _archive_files(archive)
        except (tarfile.TarError, OSError, EOFError):
            raise GitHubError("GitHub's archive of it couldn't be read")
        app = _send("POST", "/apps/import", user_id, archive, name=(name or "").strip() or about["name"],
                    origin=f"{repo}@{sha[:7]}")
    with lock, conn:
        conn.execute(f"INSERT INTO app_github ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, 0, 0)",
                     (app["id"], user_id, repo, branch, sha, json.dumps(synced), _now()))
    return app


# --- Back to GitHub, as pull requests ----------------------------------------------------------

def writable(branch: str, link: dict, default_branch: str):
    """The one rule: labb writes labb/… branches, and never the default branch or the one the app is from"""
    if not branch.startswith(PREFIX) or branch in (default_branch, link["base_branch"]) or not BRANCH.match(branch):
        raise GitHubError(f"labb only writes branches of its own ({PREFIX}…), never {branch!r}")


# --- The app's history (its git repository in the spawner): what a push takes, as one commit ---------

# How many of the versions a push takes its commit's message lists
MAX_LISTED = 50


def _save_pending(app_id: str, user_id: str) -> str | None:
    """Changes not saved as a version yet, saved; the current version, which a push takes up to"""
    found = app_tools.call("POST", f"/apps/{app_id}/versions", user_id,
                           json={"message": "Changes not saved yet, saved before pushing"}).json()
    return found.get("current")


def unpushed(app_id: str, user_id: str) -> dict:
    """The versions since the last one pushed (oldest first), and the files changed since the current one"""
    return app_tools.call("GET", f"/apps/{app_id}/versions/unpushed", user_id).json()


def _mark_pushed(app_id: str, user_id: str, version: str | None):
    if version:
        app_tools.call("POST", f"/apps/{app_id}/versions/{version}/pushed", user_id)


def squashed(versions: list[dict]) -> tuple[str, str]:
    """A push's commit, from the versions it takes: its title (the one version's, or the first that isn't
    only a build, and how many more) and its body (each version, oldest first)"""
    if not versions:
        return "Changes from labb", ""
    named = [v for v in versions if not re.fullmatch(r"Build \d+( \(.*\))?", v["message"])] or versions
    title = named[0]["message"] if len(versions) == 1 else f"{named[0]['message']} (and {len(versions) - 1} more)"
    if len(title) > MAX_TITLE:
        title = title[:MAX_TITLE - 1].rstrip() + "…"
    listed = [f"- {v['message']} ({v['id'][:8]})" for v in versions[:MAX_LISTED]]
    if len(versions) > MAX_LISTED:
        listed.append(f"- …and {len(versions) - MAX_LISTED} more")
    return title, f"{len(versions)} version{'s' if len(versions) != 1 else ''} from labb, as one commit:\n" + "\n".join(listed)


def _message(title: str, body: str) -> str:
    return f"{title}\n\n{body}".strip() if body else title


def _pull(token: str, link: dict) -> dict | None:
    if not link["pr_number"]:
        return None
    return call(token, "GET", f"/repos/{link['repo']}/pulls/{link['pr_number']}").json()


def _slug(app_id: str, user_id: str) -> str:
    app = app_tools.owned(app_id, user_id) or {}
    return re.sub(r"[^a-z0-9]+", "-", (app.get("name") or "app").lower()).strip("-")[:40] or "app"


def status(app_id: str, user_id: str) -> dict:
    """Where the app's files are on GitHub and what isn't there yet; for an app with no repository,
    only `repo: None`, the person's GitHub login and a name for a new one"""
    link = link_of(app_id, user_id)
    if link is None:
        app = app_tools.owned(app_id, user_id)
        if not app:
            raise GitHubError("No such app")
        return {"repo": None, "login": login_of(user_id), "via": via(user_id), "name": _slug(app_id, user_id),
                "legacy": bool(app.get("legacy"))}
    token = _token(user_id)
    with AppFiles(app_id, user_id) as files:
        now_files = files.index
    pull = _pull(token, link)
    head = call(token, "GET", f"/repos/{link['repo']}/commits/{link['base_branch']}",
                headers={"Accept": "application/vnd.github.sha"}).text.strip()
    behind = 0
    if head != link["base_sha"]:
        behind = call(token, "GET", f"/repos/{link['repo']}/compare/{link['base_sha']}...{head}").json().get("ahead_by", 0)
    open_pull = pull is not None and pull["state"] == "open"
    taken = unpushed(app_id, user_id)
    return {
        "versions": [{key: v[key] for key in ("id", "message", "at", "files")} for v in taken["versions"]],
        "pending": taken["unsaved"],
        "repo": link["repo"], "base_branch": link["base_branch"], "base_sha": link["base_sha"], "login": login_of(user_id),
        "unpushed": changes(link["synced"], now_files),
        "pull_request": None if pull is None else {"number": pull["number"], "url": pull["html_url"], "title": pull["title"],
                                                  "state": "merged" if pull.get("merged_at") else pull["state"],
                                                  "branch": link["branch"]},
        "open": open_pull, "behind": behind, "own": link["own"], "auto_push": link["auto_push"], "via": via(user_id),
        "imported": bool((app_tools.owned(app_id, user_id) or {}).get("own_build")),
    }


def pull_request(app_id: str, user_id: str, title: str, body: str = "") -> dict:
    """The app's changes pushed to its pull request's branch (a new labb/… one, made from the commit
    its files started from, unless one is open), and the pull request opened if it isn't"""
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app isn't from GitHub")
    token, repo = _token(user_id), link["repo"]
    with _push_lock(app_id):
        current = _save_pending(app_id, user_id)
        named, listed = squashed(unpushed(app_id, user_id)["versions"])
        body = "\n\n".join(part for part in ((body or "").strip(), listed) if part)
        with AppFiles(app_id, user_id) as files:
            made = _push(app_id, link, token, repo, files, (title or "").strip() or named, body)
        _mark_pushed(app_id, user_id, current)
    return made


def _push(app_id: str, link: dict, token: str, repo: str, files: AppFiles, title: str, body: str) -> dict:
    user_id = link["user_id"]
    default = call(token, "GET", f"/repos/{repo}").json()["default_branch"]
    pull = _pull(token, link)
    if pull is not None and pull["state"] == "open":
        branch = link["branch"]
        writable(branch, link, default)
        head = call(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}").json()["object"]["sha"]
        if head != link["pushed_sha"]:
            raise GitHubError(f"Someone else pushed to {branch} since labb did: merge or close its pull request "
                              f"(#{pull['number']}) first, then update the app from GitHub")
        parent = head
    else:
        branch = f"{PREFIX}{_slug(app_id, user_id)}-{random.token_hex(3)}"
        writable(branch, link, default)
        # After a merged one, from what was merged, so the new one only shows what's new
        merged = pull is not None and pull.get("merged_at") and link["pushed_sha"]
        parent, pull = (link["pushed_sha"] if merged else link["base_sha"]), None
    # What the commit changes: the app's files against its parent's, as GitHub has them
    found = changes(_tree_files(token, repo, parent), files.index)
    if not any(found.values()):
        raise GitHubError("Its files are the same as on GitHub already: nothing to push")
    if sum(map(len, found.values())) > MAX_CHANGED:
        raise GitHubError(f"More than {MAX_CHANGED} files changed: too many for one push")
    title = (title or "").strip()[:MAX_TITLE] or "Changes from labb"
    commit = _commit(token, repo, files, found, parent, _message(title, (body or "").strip()[:MAX_BODY]))
    if pull is None:
        call(token, "POST", f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit})
        pull = call(token, "POST", f"/repos/{repo}/pulls", json={
            "title": title, "head": branch, "base": link["base_branch"],
            "body": ((body or "").strip()[:MAX_BODY] + "\n\n" if (body or "").strip() else "") + "_Opened from labb._"}).json()
    else:
        # Fast-forward only: never over someone else's commits
        call(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": commit, "force": False})
    _update_link(app_id, synced=dict(files.index), branch=branch, pr_number=pull["number"], pr_url=pull["html_url"], pushed_sha=commit)
    return {"url": pull["html_url"], "number": pull["number"], "branch": branch, "commit": commit,
            "files": {k: len(v) for k, v in found.items()}}


def _commit(token: str, repo: str, files: AppFiles, found: dict, parent: str, message: str, whole: bool = False) -> str:
    """A commit on `parent` with the app's files `found` changed (added, changed, removed); `whole`
    makes its tree the app's files and nothing else"""
    entries = []
    for path in found["added"] + found["changed"]:
        # One file at a time
        blob = call(token, "POST", f"/repos/{repo}/git/blobs",
                    json={"content": b64encode(files.read(path)).decode(), "encoding": "base64"}).json()
        entries.append({"path": path, "mode": files.index[path][1], "type": "blob", "sha": blob["sha"]})
    entries += [{"path": path, "mode": "100644", "type": "blob", "sha": None} for path in found["removed"]]
    tree_of = {"tree": entries}
    if not whole:
        tree_of["base_tree"] = call(token, "GET", f"/repos/{repo}/git/commits/{parent}").json()["tree"]["sha"]
    tree = call(token, "POST", f"/repos/{repo}/git/trees", json=tree_of).json()["sha"]
    return call(token, "POST", f"/repos/{repo}/git/commits", json={"message": message, "tree": tree, "parents": [parent]}).json()["sha"]


# --- A repository of its own, for an app made here -------------------------------------------------

# One push at a time per app (a build's push and the person's)
_pushing: dict[str, threading.Lock] = {}
_pushing_lock = threading.Lock()


def _push_lock(app_id: str) -> threading.Lock:
    with _pushing_lock:
        return _pushing.setdefault(app_id, threading.Lock())


def _head(token: str, repo: str, branch: str, tries: int = 5) -> str:
    """The branch's latest commit; a repository just made may take a moment to have it"""
    for attempt in range(tries):
        try:
            return call(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}").json()["object"]["sha"]
        except GitHubError:
            if attempt == tries - 1:
                raise
            time.sleep(1 + attempt)


def create_repo(app_id: str, user_id: str, name: str = "", description: str = "", auto_push: bool = True) -> dict:
    """A new private repository of the person's for the app, with its files as the first commit on its
    default branch; from then on `push` keeps it up to date"""
    if link_of(app_id, user_id) is not None:
        raise GitHubError("This app has a repository on GitHub already")
    app = app_tools.owned(app_id, user_id)
    if not app:
        raise GitHubError("No such app")
    if app.get("legacy"):
        raise GitHubError("This app has no files of its own to push")
    token = _token(user_id)
    name = (name or "").strip() or _slug(app_id, user_id)
    if not NAME.match(name) or name in (".", ".."):
        raise GitHubError("A repository's name is letters, digits, '-', '_' and '.', e.g. my-shop")
    # The history up to now is what the first commit has
    current = _save_pending(app_id, user_id)
    with _push_lock(app_id), AppFiles(app_id, user_id) as files:
        if not files.index:
            raise GitHubError("It has no files to push yet")
        if len(files.index) > MAX_FIRST:
            raise GitHubError(f"It has more than {MAX_FIRST} files: too many for labb to push")
        made = call(token, "POST", "/user/repos", json={
            "name": name, "private": True, "auto_init": True,
            "description": (description or "").strip()[:300] or f"{app.get('name') or name}, made in labb"}).json()
        repo, branch = made["full_name"], made["default_branch"]
        # GitHub's first commit (a README) is only there so its git API works: the app's files replace it
        parent = _head(token, repo, branch)
        found = {"added": sorted(files.index), "changed": [], "removed": []}
        commit = _commit(token, repo, files, found, parent, "The app, from labb", whole=True)
        call(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": commit, "force": False})
        with lock, conn:
            conn.execute(f"INSERT INTO app_github ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, 1, ?)",
                         (app_id, user_id, repo, branch, commit, json.dumps(files.index), commit, _now(), int(auto_push)))
    _mark_pushed(app_id, user_id, current)
    return {"repo": repo, "url": made["html_url"], "branch": branch, "commit": commit, "files": len(files.index)}


def connect_repo(app_id: str, user_id: str, repo: str, auto_push: bool = True) -> dict:
    """The app made here linked to a repository the person has already, on its default branch: an empty
    one (or one with only GitHub's starter files, taken into the app first) becomes its own and gets
    its files; one with code of its own is linked as an imported app is, so the app's files go back as
    a pull request"""
    if link_of(app_id, user_id) is not None:
        raise GitHubError("This app has a repository on GitHub already")
    app = app_tools.owned(app_id, user_id)
    if not app:
        raise GitHubError("No such app")
    if app.get("legacy"):
        raise GitHubError("This app has no files of its own to keep on GitHub")
    token, repo = _token(user_id), _repo(repo)
    about = call(token, "GET", f"/repos/{repo}").json()
    if not (about.get("permissions") or {}).get("push", True):
        raise GitHubError(f"You can't push to {repo}: pick a repository of yours, or one you may write to")
    repo, branch = about.get("full_name") or repo, about["default_branch"]
    with _push_lock(app_id), AppFiles(app_id, user_id) as files:
        if not files.index:
            raise GitHubError("It has no files to push yet")
        if len(files.index) > MAX_FIRST:
            raise GitHubError(f"It has more than {MAX_FIRST} files: too many for labb to push")
        found = call(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}", allow=(404, 409))
        if found.status_code != 200:
            # Empty: GitHub's git API needs a first commit, which the app's files then replace
            call(token, "PUT", f"/repos/{repo}/contents/README.md",
                 json={"message": "First commit", "content": b64encode(f"# {about.get('name') or repo}\n".encode()).decode(),
                       "branch": branch})
            head = _head(token, repo, branch)
            theirs, starters = {}, []
        else:
            head = found.json()["object"]["sha"]
            theirs = _tree_files(token, repo, head)
            starters = [p for p in theirs if "/" not in p and STARTER.match(p)]
        if len(starters) < len(theirs):
            # Code of its own: the app's files go back as a pull request, as for an imported app
            with lock, conn:
                conn.execute(f"INSERT INTO app_github ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, 0, 0)",
                             (app_id, user_id, repo, branch, head, json.dumps(theirs), _now()))
            return {"repo": repo, "url": f"https://github.com/{repo}", "branch": branch, "own": False,
                    "unpushed": changes(theirs, files.index)}
        # GitHub's starter files the app doesn't have come into it, so the repository keeps them
        taken = [p for p in starters if p not in files.index]
        for path in taken:
            blob = call(token, "GET", f"/repos/{repo}/git/blobs/{theirs[path][0]}").json()
            if blob.get("size", 0) > MAX_STARTER:
                raise GitHubError(f"{path} on GitHub is too big to take into the app")
            try:
                text = b64decode(blob["content"]).decode()
            except (ValueError, UnicodeDecodeError):
                raise GitHubError(f"{path} on GitHub isn't text, so labb can't take it into the app")
            app_tools.call("PUT", app_tools._file(app_id, path), user_id, json={"content": text})
    current = _save_pending(app_id, user_id)
    with _push_lock(app_id), AppFiles(app_id, user_id) as files:
        whole = not theirs
        found = {"added": sorted(files.index), "changed": [], "removed": []} if whole else changes(theirs, files.index)
        commit = _commit(token, repo, files, found, head, "The app, from labb", whole=whole)
        call(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": commit, "force": False})
        with lock, conn:
            conn.execute(f"INSERT INTO app_github ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, 1, ?)",
                         (app_id, user_id, repo, branch, commit, json.dumps(files.index), commit, _now(), int(auto_push)))
    _mark_pushed(app_id, user_id, current)
    return {"repo": repo, "url": f"https://github.com/{repo}", "branch": branch, "own": True, "commit": commit,
            "files": len(files.index), "taken": taken}


def push(app_id: str, user_id: str, message: str = "", how: str = "main") -> dict:
    """The versions since the last push, as one commit: straight onto the default branch of the app's own
    repository (`how` "main"), as a fast-forward of what labb pushed last, never over commits made
    elsewhere; or (`how` "pull_request") on a labb/… branch, with its pull request"""
    if how not in ("main", "pull_request"):
        raise GitHubError("Push to main, or open a pull request")
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app has no repository on GitHub yet")
    if how == "pull_request":
        return {**pull_request(app_id, user_id, message), "how": how}
    if not link["own"]:
        raise GitHubError("This app's repository isn't one labb made for it: its changes go back as a pull request")
    token, repo, branch = _token(user_id), link["repo"], link["base_branch"]
    with _push_lock(app_id):
        link = link_of(app_id, user_id) or link
        pull = _pull(token, link)
        if pull is not None and pull["state"] == "open":
            raise GitHubError(f"labb's pull request #{pull['number']} is still open: merge or close it first, or add "
                              "these changes to it")
        head = _head(token, repo, branch, tries=1)
        # Not what labb pushed, but the same files (its pull request merged): carry on from there
        if head != link["pushed_sha"] and any(changes(link["synced"], _tree_files(token, repo, head)).values()):
            raise GitHubError(f"{branch} on GitHub has commits labb doesn't have: update the app from GitHub first, or, "
                              "with changes here too, open a pull request with them")
        current = _save_pending(app_id, user_id)
        named, listed = squashed(unpushed(app_id, user_id)["versions"])
        title = (message or "").strip()[:MAX_TITLE] or named
        with AppFiles(app_id, user_id) as files:
            found = changes(_tree_files(token, repo, head), files.index)
            if not any(found.values()):
                _mark_pushed(app_id, user_id, current)
                raise GitHubError("Its files are the same as on GitHub already: nothing to push")
            if sum(map(len, found.values())) > MAX_CHANGED:
                raise GitHubError(f"More than {MAX_CHANGED} files changed: too many for one push")
            commit = _commit(token, repo, files, found, head, _message(title, listed))
            call(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": commit, "force": False})
            _update_link(app_id, synced=dict(files.index), base_sha=commit, pushed_sha=commit)
        _mark_pushed(app_id, user_id, current)
    return {"url": f"https://github.com/{repo}/commit/{commit}", "branch": branch, "commit": commit, "how": how,
            "title": title, "files": {k: len(v) for k, v in found.items()}}


def set_auto_push(app_id: str, user_id: str, on: bool):
    link = link_of(app_id, user_id)
    if link is None or not link["own"]:
        raise GitHubError("Only an app's own repository (one labb made for it) is pushed by itself")
    _update_link(app_id, auto_push=int(on))


def unlink(app_id: str, user_id: str):
    """labb stops keeping the app's repository (one it made, or one it was connected to); the
    repository stays on GitHub"""
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app has no repository on GitHub")
    # An imported app is its repository's code: only one made here lets go of it
    if not link["own"] and (app_tools.owned(app_id, user_id) or {"own_build": True}).get("own_build"):
        raise GitHubError("This app was imported from its repository, so it stays linked to it")
    forget_app(app_id)


def after_build(app_id: str, user_id: str, built: dict):
    """A good build of an app whose own repository is pushed by itself: pushed, in the background; what
    went wrong goes to the person's inbox"""
    link = link_of(app_id, user_id)
    if not built.get("ok") or link is None or not link["own"] or not link["auto_push"]:
        return

    def work():
        try:
            push(app_id, user_id)
        except GitHubError as e:
            # Nothing new, or the person chose a pull request for these changes: it waits for them
            if "nothing to push" in str(e) or "is still open" in str(e):
                return
            from labb.server import inbox
            inbox.add(user_id, "github", f"Couldn't push {link['repo']} to GitHub", str(e), link=f"/apps/{app_id}",
                      key=f"github:{app_id}", level="error")
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Pushing app %s to GitHub", app_id)

    threading.Thread(target=work, name=f"github-push-{app_id}", daemon=True).start()


def update_from_github(app_id: str, user_id: str) -> dict:
    """The app's files as the base branch has them now, when it has nothing unpushed and no pull
    request open (those would be lost); build it afterwards to run them"""
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app isn't from GitHub")
    token, repo = _token(user_id), link["repo"]
    pull = _pull(token, link)
    if pull is not None and pull["state"] == "open":
        raise GitHubError(f"Its pull request #{pull['number']} is still open: merge or close it on GitHub first")
    with AppFiles(app_id, user_id) as files:
        unpushed = changes(link["synced"], files.index)
    if any(unpushed.values()):
        raise GitHubError("It has changes that aren't on GitHub: open a pull request with them first")
    sha = call(token, "GET", f"/repos/{repo}/commits/{link['base_branch']}", headers={"Accept": "application/vnd.github.sha"}).text.strip()
    with tempfile.TemporaryDirectory(prefix="labb-update-") as folder:
        archive = Path(folder) / "repo.tar.gz"
        _archive(token, repo, sha, archive)
        synced = _archive_files(archive)
        _send("PUT", f"/apps/{app_id}/source", user_id, archive, origin=f"{repo}@{sha[:7]}")
    _update_link(app_id, base_sha=sha, synced=synced, branch=None, pr_number=None, pr_url=None,
                 pushed_sha=sha if link["own"] else None)
    return {"base_sha": sha, "files": len(synced)}


# --- How labb runs an imported app ----------------------------------------------------------------
#
# A repository with no Dockerfile (or none that runs here) gets labb's own, .labb/Dockerfile, made from
# one of these kinds as the person picks (or written by its chat). Every app's server runs read-only but
# /tmp and /data, as an unprivileged user with no capabilities, and serves on $PORT (8080).

DOCKERFILES = (".labb/Dockerfile", "backend/Dockerfile", "Dockerfile")
KINDS = {"static": "A website of files (HTML, CSS, JavaScript), served as they are",
         "node": "A Node.js server (package.json): npm install, then its start command",
         "python": "A Python server: its requirements, then its start command"}
FOLDER = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
# Caddy as the app fronts have it (spawner/front/Dockerfile): the image's binary has a file capability,
# which a container with every capability dropped can't run, so it's copied without it
CADDY = "caddy:2.10.2-alpine"


def caddyfile(spa: bool) -> str:
    """A website's server: clean addresses find their page (/about: about.html or about/index.html, as a
    Next.js export writes them), a single-page app gets index.html for the rest, and the site's own
    404.html answers what isn't there"""
    fallback = " /index.html" if spa else ""
    return ("{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n}\n\n:{$PORT:8080} {\n\troot * /srv\n\tencode gzip\n"
            f"\ttry_files {{path}} {{path}}.html {{path}}/index.html{fallback}\n\tfile_server\n"
            "\thandle_errors 404 {\n\t\trewrite * /404.html\n\t\tfile_server\n\t}\n}\n")


def dockerfile_for(kind: str, folder: str = ".", spa: bool = False, start: str = "", build: str = "") -> dict[str, str]:
    """labb's files to run an imported app of this kind: path: content. A static website with a build
    command is built by Node first (a Next.js export, Vite), and its output folder served."""
    head = "# labb's own (never in its pull requests): how labb runs this repository\n"
    if kind == "static":
        source = "." if folder in ("", ".") else folder
        built = (f"FROM node:24-alpine AS build\nWORKDIR /app\nCOPY . .\n"
                 "RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund\n"
                 f"RUN {build}\n\n") if build else ""
        copy = f"COPY --from=build /app/{source} /srv\n" if build else f"COPY {source} /srv\n"
        return {
            ".labb/Dockerfile": head + built + f"FROM {CADDY}\n"
            "RUN cp /usr/bin/caddy /usr/bin/caddy.plain && mv /usr/bin/caddy.plain /usr/bin/caddy\n"
            + copy + "COPY .labb/Caddyfile /etc/caddy/Caddyfile\n"
            "ENV XDG_CONFIG_HOME=/tmp/config XDG_DATA_HOME=/tmp/data\nEXPOSE 8080\n"
            'CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]\n',
            ".labb/Caddyfile": caddyfile(spa),
        }
    command = json.dumps(["sh", "-c", start])
    if kind == "node":
        return {".labb/Dockerfile": head + "FROM node:24-alpine\nWORKDIR /app\nCOPY . .\n"
                "RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund\n"
                + (f"RUN {build}\n" if build else "")
                + "ENV PORT=8080 NODE_ENV=production HOME=/tmp npm_config_cache=/tmp/.npm\nEXPOSE 8080\n"
                f"CMD {command}\n"}
    return {".labb/Dockerfile": head + "FROM python:3.14-slim\nWORKDIR /app\nCOPY . .\n"
            "RUN if [ -f requirements.txt ]; then pip install --no-cache-dir -r requirements.txt; "
            "elif [ -f pyproject.toml ]; then pip install --no-cache-dir .; fi\n"
            + (f"RUN {build}\n" if build else "")
            + "ENV PORT=8080 PYTHONUNBUFFERED=1 HOME=/tmp\nEXPOSE 8080\n"
            f"CMD {command}\n"}


def run_setup(app_id: str, user_id: str) -> dict:
    """How the imported app is run: its Dockerfile, if it has one, and what to suggest if not"""
    paths = [f["path"] for f in app_tools.call("GET", f"/apps/{app_id}/files", user_id).json()]
    present = set(paths)
    dockerfile = next((name for name in DOCKERFILES if name in present), None)
    # Folders with an index.html, the top one first: where a website's files are
    folders = sorted({p.rsplit("/", 1)[0] if "/" in p else "." for p in paths
                      if p.rsplit("/", 1)[-1] == "index.html" and not _ours(p) and "node_modules/" not in p},
                     key=lambda f: (f != ".", f.count("/"), f))[:20]
    build, output = "", None
    if "package.json" in present:
        suggested, start = "node", "npm start"
        # A site that builds to files: a Next.js static export (out/), or Vite (dist/)
        output = _static_output(app_id, user_id, present)
        if output:
            suggested, start, build = "static", "", "npm run build"
            folders = [output] + [f for f in folders if f != output]
    elif {"requirements.txt", "pyproject.toml"} & present:
        suggested, start = "python", ""
    else:
        suggested, start = "static", ""
    return {"dockerfile": dockerfile, "suggested": suggested, "start": start, "build": build, "folders": folders or ["."],
            "kinds": [{"name": k, "description": v} for k, v in KINDS.items()]}


def _static_output(app_id: str, user_id: str, present: set[str]) -> str | None:
    """Where a Node project that builds to plain files writes them, if it's one: out/ for a Next.js
    static export, dist/ for Vite"""
    def text(path: str) -> str:
        try:
            return app_tools.call("GET", f"/apps/{app_id}/files/{path}", user_id).json().get("content") or ""
        except ValueError:
            return ""
    for name in ("next.config.ts", "next.config.mjs", "next.config.js"):
        if name in present and re.search(r"output\s*:\s*['\"]export['\"]", text(name)):
            return "out"
    if {"vite.config.ts", "vite.config.js", "vite.config.mjs"} & present:
        return "dist"
    return None


def write_run_setup(app_id: str, user_id: str, kind: str, folder: str = ".", spa: bool = False, start: str = "",
                    build: str = "") -> dict:
    """labb's .labb/Dockerfile (and what it needs) for the app, as picked; build it afterwards"""
    if kind not in KINDS:
        raise GitHubError(f"A kind is one of {', '.join(KINDS)}")
    folder = (folder or ".").strip().strip("/") or "."
    if folder != "." and not FOLDER.match(folder) or ".." in folder.split("/"):
        raise GitHubError("The folder is one of the app's, e.g. public or site/dist")
    start, build = (start or "").strip(), (build or "").strip()
    if any("\n" in text or len(text) > 300 for text in (start, build)):
        raise GitHubError("A command is one line, at most 300 characters")
    if kind != "static" and not start:
        raise GitHubError("Say the command that starts its server (on $PORT, 8080), e.g. npm start")
    files = dockerfile_for(kind, folder, spa, start, build)
    for path, content in files.items():
        app_tools.call("PUT", f"/apps/{app_id}/files/{path}", user_id, json={"content": content})
    return {"written": list(files)}


# --- Routes ---------------------------------------------------------------------------------------

router = APIRouter()


class Token(BaseModel):
    token: str = Field(min_length=1, max_length=400)


class Import(BaseModel):
    repo: str = Field(min_length=3, max_length=300)
    branch: str | None = Field(None, max_length=200)
    name: str | None = Field(None, max_length=60)


class RunSetup(BaseModel):
    kind: str = Field(max_length=20)
    folder: str = Field(".", max_length=200)
    spa: bool = False
    start: str = Field("", max_length=300)
    build: str = Field("", max_length=300)


class NewRepo(BaseModel):
    name: str = Field("", max_length=100)
    description: str = Field("", max_length=300)
    auto_push: bool = True


class Connect(BaseModel):
    repo: str = Field(min_length=3, max_length=300)
    auto_push: bool = True


class Push(BaseModel):
    message: str = Field("", max_length=MAX_TITLE)
    # Straight onto main, or as a pull request
    how: str = Field("main", pattern="^(main|pull_request)$")


class Linked(BaseModel):
    auto_push: bool


class PullRequest(BaseModel):
    title: str = Field("", max_length=MAX_TITLE)
    body: str = Field("", max_length=MAX_BODY)


def _said(work):
    """GitHub's refusals, and the spawner's (as app_tools.call says them), for the person"""
    try:
        return work()
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/github/token")
def get_token(user: dict = Depends(current_user)):
    """Who labb is on the person's GitHub, how (their token, or their connected account), and whether
    this server lets people connect GitHub in Settings → Integrations"""
    return {"login": login_of(user["id"]), "via": via(user["id"]), "integration": "github" in integrations.configured()}


@router.put("/github/token")
def put_token(body: Token, user: dict = Depends(current_user)):
    return {"login": _said(lambda: save_token(user["id"], body.token))}


@router.delete("/github/token", status_code=204)
def delete_token(user: dict = Depends(current_user)):
    forget_token(user["id"])


@router.get("/github/repos")
def list_repos(user: dict = Depends(current_user)):
    """Repositories the token can push to, most recently changed first, to pick from"""
    def work():
        found = call(_token(user["id"]), "GET", "/user/repos", params={"sort": "pushed", "per_page": 100}).json()
        return [{"full_name": r["full_name"], "default_branch": r["default_branch"], "private": r["private"]}
                for r in found if (r.get("permissions") or {}).get("push")]
    return _said(work)


@router.post("/apps/github", status_code=201)
def import_app(body: Import, user: dict = Depends(current_user)):
    return _said(lambda: import_repo(user["id"], body.repo, body.branch, body.name))


@router.get("/apps/{app_id}/github")
def get_status(app_id: str, user: dict = Depends(current_user)):
    return _said(lambda: status(apps.checked(app_id), user["id"]))


@router.post("/apps/{app_id}/github/pull-request")
def make_pull_request(app_id: str, body: PullRequest, user: dict = Depends(current_user)):
    return _said(lambda: pull_request(apps.checked(app_id), user["id"], body.title, body.body))


@router.post("/apps/{app_id}/github/repo", status_code=201)
def make_repo(app_id: str, body: NewRepo, user: dict = Depends(current_user)):
    return _said(lambda: create_repo(apps.checked(app_id), user["id"], body.name, body.description, body.auto_push))


@router.post("/apps/{app_id}/github/connect", status_code=201)
def connect(app_id: str, body: Connect, user: dict = Depends(current_user)):
    return _said(lambda: connect_repo(apps.checked(app_id), user["id"], body.repo, body.auto_push))


@router.post("/apps/{app_id}/github/push")
def push_app(app_id: str, body: Push, user: dict = Depends(current_user)):
    return _said(lambda: push(apps.checked(app_id), user["id"], body.message, body.how))


@router.put("/apps/{app_id}/github")
def put_link(app_id: str, body: Linked, user: dict = Depends(current_user)):
    _said(lambda: set_auto_push(apps.checked(app_id), user["id"], body.auto_push))
    return {"auto_push": body.auto_push}


@router.delete("/apps/{app_id}/github", status_code=204)
def delete_link(app_id: str, user: dict = Depends(current_user)):
    _said(lambda: unlink(apps.checked(app_id), user["id"]))


@router.get("/apps/{app_id}/run-setup")
def get_run_setup(app_id: str, user: dict = Depends(current_user)):
    return _said(lambda: run_setup(apps.checked(app_id), user["id"]))


@router.put("/apps/{app_id}/run-setup")
def put_run_setup(app_id: str, body: RunSetup, user: dict = Depends(current_user)):
    return _said(lambda: write_run_setup(apps.checked(app_id), user["id"], body.kind, body.folder, body.spa, body.start, body.build))


@router.post("/apps/{app_id}/github/update")
def update(app_id: str, user: dict = Depends(current_user)):
    return _said(lambda: update_from_github(apps.checked(app_id), user["id"]))
