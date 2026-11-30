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
"""

import hashlib
import io
import json
import re
import secrets as random
import zipfile
from base64 import b64encode
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from labb.chats import conn, lock
from labb.server import app_tools, apps
from labb.server.auth_routes import current_user
from labb.server.studio import secrets

API = "https://api.github.com"
# A branch labb may write: only these, ever
PREFIX = "labb/"
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
# The most changed files one push sends (each is a request to GitHub)
MAX_CHANGED = 300
MAX_TITLE = 200
MAX_BODY = 20_000

with lock, conn:
    conn.execute("CREATE TABLE IF NOT EXISTS github_tokens (user_id TEXT PRIMARY KEY, token TEXT NOT NULL, "
                 "login TEXT NOT NULL, created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_github (app_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, repo TEXT NOT NULL, "
        "base_branch TEXT NOT NULL, base_sha TEXT NOT NULL, synced TEXT NOT NULL, branch TEXT, pr_number INTEGER, "
        "pr_url TEXT, pushed_sha TEXT, updated_at TEXT NOT NULL)"
    )

# Calls to GitHub (tests replace its transport)
http = httpx.Client(base_url=API, timeout=60, follow_redirects=True,
                    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})


class GitHubError(ValueError):
    """What GitHub (or labb, on its behalf) refused, said for the person"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- Tokens --------------------------------------------------------------------------------

def token_of(user_id: str) -> str | None:
    with lock:
        row = conn.execute("SELECT token FROM github_tokens WHERE user_id = ?", (user_id,)).fetchone()
    return secrets.fernet().decrypt(row[0].encode()).decode() if row else None


def login_of(user_id: str) -> str | None:
    with lock:
        row = conn.execute("SELECT login FROM github_tokens WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def call(token: str, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}
        response = http.request(method, path, headers=headers, **kwargs)
    except httpx.HTTPError as e:
        raise GitHubError(f"Couldn't reach GitHub: {e}")
    if response.status_code == 401:
        raise GitHubError("GitHub didn't take the token: it may have expired or been revoked. Give labb a new one")
    if response.status_code >= 400:
        try:
            message = response.json().get("message", response.text)
        except ValueError:
            message = response.text
        if response.status_code in (403, 404) and method != "GET":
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
        raise GitHubError("labb has no GitHub token of yours yet: add one (Apps → New app → From GitHub)")
    return token


# --- What an app came from -------------------------------------------------------------------

COLUMNS = "app_id, user_id, repo, base_branch, base_sha, synced, branch, pr_number, pr_url, pushed_sha, updated_at"


def link_of(app_id: str, user_id: str) -> dict | None:
    with lock:
        row = conn.execute(f"SELECT {COLUMNS} FROM app_github WHERE app_id = ? AND user_id = ?", (app_id, user_id)).fetchone()
    if row is None:
        return None
    found = dict(zip([c.strip() for c in COLUMNS.split(",")], row))
    found["synced"] = json.loads(found["synced"])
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


def _archive_files(data: bytes) -> dict[str, list]:
    """What labb takes of a repository's .tar.gz, as the spawner does (plain files, none of .git):
    path: [blob sha, mode]"""
    import tarfile
    found = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            parts = member.name.strip("/").split("/")[1:]
            if not parts or not member.isfile() or parts[0] == ".git" or any(p in ("", ".", "..") for p in parts):
                continue
            with archive.extractfile(member) as given:
                found["/".join(parts)] = [blob_sha(given.read()), "100755" if member.mode & 0o111 else "100644"]
    return found


def _app_files(app_id: str, user_id: str) -> dict[str, tuple[bytes, str]]:
    """The app's files as they are now: path: (content, mode), from the spawner's zip of them"""
    response = app_tools.call("GET", f"/apps/{app_id}/source/download", user_id, timeout=300, params={"name": "app"})
    found = {}
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        for info in archive.infolist():
            path = info.filename.split("/", 1)[1] if "/" in info.filename else ""
            if not path or info.is_dir() or path == ".git" or path.startswith(".git/"):
                continue
            executable = (info.external_attr >> 16) & 0o111
            found[path] = (archive.read(info), "100755" if executable else "100644")
    return found


def _tree_files(token: str, repo: str, commit: str) -> dict[str, list]:
    """A commit's files as labb takes them (plain files: no links, no submodules): path: [blob sha, mode]"""
    tree = call(token, "GET", f"/repos/{repo}/git/commits/{commit}").json()["tree"]["sha"]
    listed = call(token, "GET", f"/repos/{repo}/git/trees/{tree}", params={"recursive": "1"}).json()
    if listed.get("truncated"):
        raise GitHubError("GitHub's list of its files was cut short: the repository is too big for labb")
    return {e["path"]: [e["sha"], e["mode"]] for e in listed["tree"]
            if e["type"] == "blob" and e["mode"] in ("100644", "100755") and not e["path"].startswith(".git/")}


def changes(synced: dict, files: dict) -> dict:
    """What differs from GitHub's: {"added", "changed", "removed"} paths"""
    now = {path: [blob_sha(data), mode] for path, (data, mode) in files.items()}
    return {"added": sorted(p for p in now if p not in synced),
            "changed": sorted(p for p in now if p in synced and now[p] != list(synced[p])),
            "removed": sorted(p for p in synced if p not in now)}


def _repo(repo: str) -> str:
    repo = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not REPO.match(repo):
        raise GitHubError("A repository is owner/name, e.g. octocat/hello-world")
    return repo


def _archive(token: str, repo: str, sha: str) -> bytes:
    return call(token, "GET", f"/repos/{repo}/tarball/{sha}", timeout=300).content


def import_repo(user_id: str, repo: str, branch: str | None = None, name: str | None = None) -> dict:
    """A new app from the repository's branch (its default one if not said)"""
    token, repo = _token(user_id), _repo(repo)
    about = call(token, "GET", f"/repos/{repo}").json()
    branch = (branch or "").strip() or about["default_branch"]
    if not BRANCH.match(branch):
        raise GitHubError("That isn't a branch name")
    sha = call(token, "GET", f"/repos/{repo}/commits/{branch}", headers={"Accept": "application/vnd.github.sha"}).text.strip()
    data = _archive(token, repo, sha)
    try:
        synced = _archive_files(data)
    except Exception:
        raise GitHubError("GitHub's archive of it couldn't be read")
    app = app_tools.call("POST", "/apps/import", user_id, timeout=900, content=data,
                         params={"name": (name or "").strip() or about["name"], "origin": f"{repo}@{sha[:7]}"}).json()
    with lock, conn:
        conn.execute(f"INSERT INTO app_github ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?)",
                     (app["id"], user_id, repo, branch, sha, json.dumps(synced), _now()))
    return app


# --- Back to GitHub, as pull requests ----------------------------------------------------------

def writable(branch: str, link: dict, default_branch: str):
    """The one rule: labb writes labb/… branches, and never the default branch or the one the app is from"""
    if not branch.startswith(PREFIX) or branch in (default_branch, link["base_branch"]) or not BRANCH.match(branch):
        raise GitHubError(f"labb only writes branches of its own ({PREFIX}…), never {branch!r}")


def _pull(token: str, link: dict) -> dict | None:
    if not link["pr_number"]:
        return None
    return call(token, "GET", f"/repos/{link['repo']}/pulls/{link['pr_number']}").json()


def status(app_id: str, user_id: str) -> dict:
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app isn't from GitHub")
    token = _token(user_id)
    files = _app_files(app_id, user_id)
    pull = _pull(token, link)
    head = call(token, "GET", f"/repos/{link['repo']}/commits/{link['base_branch']}",
                headers={"Accept": "application/vnd.github.sha"}).text.strip()
    behind = 0
    if head != link["base_sha"]:
        behind = call(token, "GET", f"/repos/{link['repo']}/compare/{link['base_sha']}...{head}").json().get("ahead_by", 0)
    open_pull = pull is not None and pull["state"] == "open"
    return {
        "repo": link["repo"], "base_branch": link["base_branch"], "base_sha": link["base_sha"], "login": login_of(user_id),
        "unpushed": changes(link["synced"], files),
        "pull_request": None if pull is None else {"number": pull["number"], "url": pull["html_url"], "title": pull["title"],
                                                  "state": "merged" if pull.get("merged_at") else pull["state"],
                                                  "branch": link["branch"]},
        "open": open_pull, "behind": behind,
    }


def pull_request(app_id: str, user_id: str, title: str, body: str = "") -> dict:
    """The app's changes pushed to its pull request's branch (a new labb/… one, made from the commit
    its files started from, unless one is open), and the pull request opened if it isn't"""
    link = link_of(app_id, user_id)
    if link is None:
        raise GitHubError("This app isn't from GitHub")
    token, repo = _token(user_id), link["repo"]
    files = _app_files(app_id, user_id)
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
        app = app_tools.owned(app_id, user_id) or {}
        slug = re.sub(r"[^a-z0-9]+", "-", (app.get("name") or "app").lower()).strip("-")[:40] or "app"
        branch = f"{PREFIX}{slug}-{random.token_hex(3)}"
        writable(branch, link, default)
        # After a merged one, from what was merged, so the new one only shows what's new
        merged = pull is not None and pull.get("merged_at") and link["pushed_sha"]
        parent, pull = (link["pushed_sha"] if merged else link["base_sha"]), None
    # What the commit changes: the app's files against its parent's, as GitHub has them
    found = changes(_tree_files(token, repo, parent), files)
    if not any(found.values()):
        raise GitHubError("Its files are the same as on GitHub already: nothing to push")
    if sum(map(len, found.values())) > MAX_CHANGED:
        raise GitHubError(f"More than {MAX_CHANGED} files changed: too many for one push")
    title = (title or "").strip()[:MAX_TITLE] or "Changes from labb"
    entries = []
    for path in found["added"] + found["changed"]:
        data, mode = files[path]
        blob = call(token, "POST", f"/repos/{repo}/git/blobs", json={"content": b64encode(data).decode(), "encoding": "base64"}).json()
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
    entries += [{"path": path, "mode": "100644", "type": "blob", "sha": None} for path in found["removed"]]
    base_tree = call(token, "GET", f"/repos/{repo}/git/commits/{parent}").json()["tree"]["sha"]
    tree = call(token, "POST", f"/repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": entries}).json()["sha"]
    commit = call(token, "POST", f"/repos/{repo}/git/commits", json={"message": title, "tree": tree, "parents": [parent]}).json()["sha"]
    if pull is None:
        call(token, "POST", f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit})
        pull = call(token, "POST", f"/repos/{repo}/pulls", json={
            "title": title, "head": branch, "base": link["base_branch"],
            "body": ((body or "").strip()[:MAX_BODY] + "\n\n" if (body or "").strip() else "") + "_Opened from labb._"}).json()
    else:
        # Fast-forward only: never over someone else's commits
        call(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": commit, "force": False})
    synced = {path: [blob_sha(data), mode] for path, (data, mode) in files.items()}
    _update_link(app_id, synced=synced, branch=branch, pr_number=pull["number"], pr_url=pull["html_url"], pushed_sha=commit)
    return {"url": pull["html_url"], "number": pull["number"], "branch": branch, "commit": commit,
            "files": {k: len(v) for k, v in found.items()}}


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
    if any(changes(link["synced"], _app_files(app_id, user_id)).values()):
        raise GitHubError("It has changes that aren't on GitHub: open a pull request with them first")
    sha = call(token, "GET", f"/repos/{repo}/commits/{link['base_branch']}", headers={"Accept": "application/vnd.github.sha"}).text.strip()
    data = _archive(token, repo, sha)
    synced = _archive_files(data)
    app_tools.call("PUT", f"/apps/{app_id}/source", user_id, timeout=300, content=data, params={"origin": f"{repo}@{sha[:7]}"})
    _update_link(app_id, base_sha=sha, synced=synced, branch=None, pr_number=None, pr_url=None, pushed_sha=None)
    return {"base_sha": sha, "files": len(synced)}


# --- Routes ---------------------------------------------------------------------------------------

router = APIRouter()


class Token(BaseModel):
    token: str = Field(min_length=1, max_length=400)


class Import(BaseModel):
    repo: str = Field(min_length=3, max_length=300)
    branch: str | None = Field(None, max_length=200)
    name: str | None = Field(None, max_length=60)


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
    return {"login": login_of(user["id"])}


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


@router.post("/apps/{app_id}/github/update")
def update(app_id: str, user: dict = Depends(current_user)):
    return _said(lambda: update_from_github(apps.checked(app_id), user["id"]))
