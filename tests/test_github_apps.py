"""Apps from GitHub (server/github_apps.py): a repository imported as an app, its changes given back
as pull requests from labb/… branches, never pushed to its main branch; against a fake GitHub (its
git data API, kept in memory) and a fake spawner."""

import io
import json
import tarfile
import zipfile
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from labb.server import app as server
from labb.chats import conn, lock
from labb.server import app_tools, auth, github_apps
from labb.server import connections as integrations

APP = "abcabcabcabc"
REPO = "octo/shop"
TOKEN = "github_pat_test"
# An OAuth token, from the person's GitHub account connected in Settings → Integrations
CONNECTED = "gho_connected"


class FakeGitHub:
    """One repository, octo/shop, with main; every write to a ref is kept, to check none is main's"""

    def __init__(self):
        self.blobs, self.trees, self.commits, self.pulls = {}, {}, {}, {}
        self.refs: dict[str, str] = {}
        self.ref_writes: list[str] = []
        self.made, self.new_repo, self.writable = False, None, True
        self.main = self.commit({"Dockerfile": b"FROM python:3.14\n", "app.py": b"print('v1')\n", "old.txt": b"x"}, [])
        self.refs["main"] = self.main

    def blob(self, data: bytes) -> str:
        sha = github_apps.blob_sha(data)
        self.blobs[sha] = data
        return sha

    def tree(self, files: dict[str, list]) -> str:
        tree_id = uuid4().hex
        self.trees[tree_id] = dict(files)
        return tree_id

    def commit(self, files: dict[str, bytes], parents: list[str]) -> str:
        tree_id = self.tree({path: [self.blob(data), "100644"] for path, data in files.items()})
        return self.commit_of(tree_id, parents)

    def commit_of(self, tree_id: str, parents: list[str], message: str = "") -> str:
        sha = uuid4().hex + "abcdefgh"
        self.commits[sha] = {"tree": tree_id, "parents": parents, "message": message}
        return sha

    def files_at(self, commit: str) -> dict[str, bytes]:
        return {path: self.blobs[sha] for path, (sha, _) in self.trees[self.commits[commit]["tree"]].items()}

    def tarball(self, commit: str) -> bytes:
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as archive:
            for path, data in self.files_at(commit).items():
                info = tarfile.TarInfo(f"octo-shop-{commit[:7]}/{path}")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return out.getvalue()

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") not in (f"Bearer {TOKEN}", f"Bearer {CONNECTED}"):
            return httpx.Response(401, json={"message": "Bad credentials"})
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        prefix = f"/repos/{REPO}"
        if path == "/user":
            return httpx.Response(200, json={"login": "octocat"})
        if path == "/user/repos" and method == "POST":
            # A new repository: this fake's one, made again with GitHub's first commit (a README)
            if body["name"] != "shop" or self.made:
                return httpx.Response(422, json={"message": "name already exists on this account"})
            self.made, self.new_repo = True, body
            self.main = self.commit({"README.md": b"# shop\n"}, [])
            self.refs = {"main": self.main}
            return httpx.Response(201, json={"full_name": REPO, "default_branch": "main", "html_url": f"https://github.com/{REPO}"})
        if path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": REPO, "default_branch": "main", "private": True, "permissions": {"push": True}}])
        if not path.startswith(prefix):
            return httpx.Response(404, json={"message": "Not Found"})
        rest = path[len(prefix):]
        if rest == "":
            return httpx.Response(200, json={"name": "shop", "full_name": REPO, "default_branch": "main",
                                             "permissions": {"push": self.writable}})
        if rest == "/contents/README.md" and method == "PUT":
            # Only on an empty repository, in these tests: its first commit
            import base64
            assert not self.refs and body["branch"] == "main"
            self.refs["main"] = self.commit({"README.md": base64.b64decode(body["content"])}, [])
            return httpx.Response(201, json={})
        if rest.startswith("/git/blobs/") and method == "GET":
            import base64
            data = self.blobs[rest.removeprefix("/git/blobs/")]
            return httpx.Response(200, json={"content": base64.b64encode(data).decode(), "encoding": "base64", "size": len(data)})
        if rest.startswith("/commits/"):
            return httpx.Response(200, text=self.refs[rest.removeprefix("/commits/")])
        if rest.startswith("/tarball/"):
            return httpx.Response(200, content=self.tarball(rest.removeprefix("/tarball/")))
        if rest.startswith("/compare/"):
            base, head = rest.removeprefix("/compare/").split("...")
            ahead, at = 0, head
            while at != base and self.commits[at]["parents"]:
                at, ahead = self.commits[at]["parents"][0], ahead + 1
            return httpx.Response(200, json={"ahead_by": ahead})
        if rest.startswith("/git/commits/") and method == "GET":
            return httpx.Response(200, json={"tree": {"sha": self.commits[rest.removeprefix("/git/commits/")]["tree"]}})
        if rest.startswith("/git/trees/") and method == "GET":
            tree = self.trees[rest.removeprefix("/git/trees/")]
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": p, "sha": s, "mode": m, "type": "blob"} for p, (s, m) in tree.items()]})
        if rest == "/git/blobs":
            import base64
            return httpx.Response(201, json={"sha": self.blob(base64.b64decode(body["content"]))})
        if rest == "/git/trees":
            files = dict(self.trees[body["base_tree"]]) if "base_tree" in body else {}
            for entry in body["tree"]:
                if entry["sha"] is None:
                    files.pop(entry["path"], None)
                else:
                    files[entry["path"]] = [entry["sha"], entry["mode"]]
            return httpx.Response(201, json={"sha": self.tree(files)})
        if rest == "/git/commits":
            return httpx.Response(201, json={"sha": self.commit_of(body["tree"], body["parents"], body["message"])})
        if rest == "/git/refs":
            name = body["ref"].removeprefix("refs/heads/")
            self.ref_writes.append(name)
            if name in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[name] = body["sha"]
            return httpx.Response(201, json={})
        if rest.startswith("/git/ref/heads/"):
            if not self.refs:
                return httpx.Response(409, json={"message": "Git Repository is empty."})
            return httpx.Response(200, json={"object": {"sha": self.refs[rest.removeprefix("/git/ref/heads/")]}})
        if rest.startswith("/git/refs/heads/") and method == "PATCH":
            name = rest.removeprefix("/git/refs/heads/")
            self.ref_writes.append(name)
            if not body.get("force") and body["sha"] not in self.ancestry(body["sha"], self.refs[name]):
                return httpx.Response(422, json={"message": "Update is not a fast forward"})
            self.refs[name] = body["sha"]
            return httpx.Response(200, json={})
        if rest == "/pulls":
            number = len(self.pulls) + 1
            self.pulls[number] = {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}", "title": body["title"],
                                  "state": "open", "merged_at": None, "head": body["head"], "base": body["base"], "body": body["body"]}
            return httpx.Response(201, json=self.pulls[number])
        if rest.startswith("/pulls/"):
            return httpx.Response(200, json=self.pulls[int(rest.removeprefix("/pulls/"))])
        return httpx.Response(404, json={"message": f"Not faked: {method} {rest}"})

    def ancestry(self, start: str, wanted: str) -> set:
        """`start` if `wanted` is among its ancestors (a fast-forward), else nothing"""
        todo, seen = [start], set()
        while todo:
            at = todo.pop()
            if at == wanted:
                return {start}
            if at in seen:
                continue
            seen.add(at)
            todo += self.commits[at]["parents"]
        return set()

    def merge(self, number: int):
        """The pull request merged into main, as a merge commit"""
        pull = self.pulls[number]
        head = self.refs[pull["head"]]
        self.refs["main"] = self.commit_of(self.commits[head]["tree"], [self.refs["main"], head])
        pull.update(state="closed", merged_at="2026-12-01T10:00:00Z")


class FakeSpawner:
    """The app's files, as the spawner keeps them"""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        # Whose app it is (anyone's, until a test says), and whether it was imported (built by its own Dockerfile)
        self.owner, self.imported = None, False
        # Its history (versions.py), as {id, message, files}, and the one last pushed
        self.versions: list[dict] = []
        self.pushed: str | None = None

    def save(self, message: str) -> str | None:
        """A version, when the files changed since the last"""
        if self.versions and self.versions[-1]["files"] == self.files:
            return None
        self.versions.append({"id": f"{len(self.versions) + 1:040x}", "message": message, "at": "2026-12-06T12:00:00Z",
                              "files": dict(self.files)})
        return self.versions[-1]["id"]

    def unpushed(self) -> list[dict]:
        ids = [v["id"] for v in self.versions]
        after = ids.index(self.pushed) + 1 if self.pushed in ids else 0
        return [{**v, "files": sorted(v["files"])} for v in self.versions[after:]]

    def unpack(self, given):
        # labb streams it from a file
        data = given.read() if hasattr(given, "read") else given
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            self.files = {m.name.split("/", 1)[1]: archive.extractfile(m).read() for m in archive if m.isfile()}

    def call(self, method, path, user_id, timeout=60, **kwargs):
        request = httpx.Request(method, "http://spawner" + path)
        if path == "/apps/import":
            self.unpack(kwargs["content"])
            self.imported = True
            self.pushed = self.save("Imported")
            return httpx.Response(201, json={"id": APP, "name": kwargs["params"]["name"], "own_build": True}, request=request)
        if path == f"/apps/{APP}/files" and method == "GET":
            return httpx.Response(200, json=[{"path": p, "size": len(d)} for p, d in self.files.items()], request=request)
        if path.startswith(f"/apps/{APP}/files/") and method == "GET":
            found = self.files.get(path.split("/files/", 1)[1])
            if found is None:
                raise ValueError("No such file")
            return httpx.Response(200, json={"content": found.decode()}, request=request)
        if path.startswith(f"/apps/{APP}/files/") and method == "PUT":
            self.files[path.split("/files/", 1)[1]] = kwargs["json"]["content"].encode()
            return httpx.Response(200, json={}, request=request)
        if path.endswith("/source") and method == "PUT":
            self.unpack(kwargs["content"])
            self.pushed = self.save("Updated from its repository") or self.pushed
            return httpx.Response(200, json={"files": len(self.files)}, request=request)
        if path == f"/apps/{APP}/versions" and method == "POST":
            saved = self.save(kwargs["json"]["message"])
            return httpx.Response(200, json={"version": saved, "current": self.versions[-1]["id"] if self.versions else None},
                                  request=request)
        if path == f"/apps/{APP}/versions/unpushed":
            unsaved = [] if self.versions and self.versions[-1]["files"] == self.files else sorted(self.files)
            return httpx.Response(200, json={"versions": self.unpushed(), "pushed": self.pushed, "unsaved": unsaved},
                                  request=request)
        if path.startswith(f"/apps/{APP}/versions/") and path.endswith("/pushed"):
            self.pushed = path.split("/")[-2]
            return httpx.Response(200, json={"pushed": self.pushed}, request=request)
        raise AssertionError(f"not faked: {method} {path}")

    def download(self, app_id, user_id, target):
        """The app's files as the spawner zips them (history=false), written to the file labb gives"""
        with zipfile.ZipFile(target, "w") as archive:
            for name, data in self.files.items():
                archive.writestr(f"app/{name}", data)


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github_apps, "http", httpx.Client(base_url=github_apps.API, transport=httpx.MockTransport(fake.handle)))
    return fake


@pytest.fixture
def spawner(monkeypatch):
    fake = FakeSpawner()
    monkeypatch.setattr(app_tools, "call", fake.call)
    monkeypatch.setattr(github_apps, "_spawner_download", fake.download)
    monkeypatch.setattr(app_tools, "owned", lambda app_id, user_id: {"id": app_id, "name": "My Shop", "own_build": fake.imported}
                        if fake.owner in (None, user_id) else None)
    return fake


@pytest.fixture
def person(accounts):
    user = auth.create_user(f"u{uuid4().hex[:10]}", "a-password")
    key, _ = auth.create_key(user["id"], "laptop")
    github_apps.forget_app(APP)
    return user, TestClient(server.app, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})


def imported(client):
    assert client.put("/github/token", json={"token": TOKEN}).json() == {"login": "octocat"}
    made = client.post("/apps/github", json={"repo": f"https://github.com/{REPO}.git"})
    assert made.status_code == 201, made.text
    return made.json()


def test_the_token_is_checked_kept_encrypted_and_forgotten(person, github):
    user, client = person
    assert client.get("/github/token").json() == {"login": None, "via": None, "integration": False}
    assert client.put("/github/token", json={"token": "wrong"}).status_code == 400
    assert client.put("/github/token", json={"token": TOKEN}).json() == {"login": "octocat"}
    from labb.chats import conn
    stored = conn.execute("SELECT token FROM github_tokens WHERE user_id = ?", (user["id"],)).fetchone()[0]
    assert TOKEN not in stored and github_apps.token_of(user["id"]) == TOKEN
    assert client.get("/github/repos").json()[0]["full_name"] == REPO
    client.delete("/github/token")
    assert client.get("/github/token").json() == {"login": None, "via": None, "integration": False}
    assert "token" in client.post("/apps/github", json={"repo": REPO}).json()["detail"]


def test_a_repository_becomes_an_app_with_nothing_unpushed(person, github, spawner):
    user, client = person
    app = imported(client)
    assert app["id"] == APP and app["name"] == "shop"
    assert spawner.files == {"Dockerfile": b"FROM python:3.14\n", "app.py": b"print('v1')\n", "old.txt": b"x"}
    found = client.get(f"/apps/{APP}/github").json()
    assert found["repo"] == REPO and found["base_branch"] == "main" and found["base_sha"] == github.main
    assert found["unpushed"] == {"added": [], "changed": [], "removed": []} and found["pull_request"] is None
    assert client.post(f"/apps/{APP}/github/pull-request", json={"title": "x"}).status_code == 400


def test_changes_go_to_a_labb_branch_and_a_pull_request_never_to_main(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"print('v2')\n"
    spawner.files["new.py"] = b"pass\n"
    del spawner.files["old.txt"]
    assert client.get(f"/apps/{APP}/github").json()["unpushed"] == {"added": ["new.py"], "changed": ["app.py"], "removed": ["old.txt"]}
    made = client.post(f"/apps/{APP}/github/pull-request", json={"title": "Version two", "body": "Checked in labb."}).json()
    assert made["branch"].startswith("labb/my-shop-") and made["number"] == 1
    assert github.refs["main"] == github.main
    pull = github.pulls[1]
    assert pull["head"] == made["branch"] and pull["base"] == "main" and "Checked in labb." in pull["body"]
    assert github.files_at(github.refs[made["branch"]]) == spawner.files
    assert github.commits[github.refs[made["branch"]]]["parents"] == [github.main]
    assert client.get(f"/apps/{APP}/github").json()["unpushed"] == {"added": [], "changed": [], "removed": []}

    # More changes go to the same pull request, as a commit on its branch
    spawner.files["app.py"] = b"print('v3')\n"
    again = client.post(f"/apps/{APP}/github/pull-request", json={"title": "Version three"}).json()
    assert again["branch"] == made["branch"] and again["number"] == 1 and len(github.pulls) == 1
    assert github.files_at(github.refs[made["branch"]])["app.py"] == b"print('v3')\n"
    assert all(name.startswith("labb/") for name in github.ref_writes)


def test_someone_elses_push_to_labbs_branch_isnt_overwritten(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"print('v2')\n"
    branch = client.post(f"/apps/{APP}/github/pull-request", json={"title": "v2"}).json()["branch"]
    theirs = github.commit({"app.py": b"theirs"}, [github.refs[branch]])
    github.refs[branch] = theirs
    spawner.files["app.py"] = b"print('v3')\n"
    refused = client.post(f"/apps/{APP}/github/pull-request", json={"title": "v3"})
    assert refused.status_code == 400 and "Someone else pushed" in refused.json()["detail"]
    assert github.refs[branch] == theirs


def test_labb_never_writes_a_branch_that_isnt_its_own():
    link = {"base_branch": "develop"}
    for branch in ("main", "develop", "feature/x", "labb", "labbish/x"):
        with pytest.raises(github_apps.GitHubError):
            github_apps.writable(branch, link, "main")
    github_apps.writable("labb/shop-abc123", link, "main")


def test_after_a_merge_the_app_updates_and_the_next_pull_request_is_new(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"print('v2')\n"
    first = client.post(f"/apps/{APP}/github/pull-request", json={"title": "v2"}).json()
    # Not while it's open: its changes would be lost here
    assert "still open" in client.post(f"/apps/{APP}/github/update").json()["detail"]
    github.merge(1)
    found = client.get(f"/apps/{APP}/github").json()
    assert found["pull_request"]["state"] == "merged" and found["behind"] == 1
    updated = client.post(f"/apps/{APP}/github/update").json()
    assert updated["base_sha"] == github.refs["main"] and spawner.files["app.py"] == b"print('v2')\n"
    spawner.files["app.py"] = b"print('v3')\n"
    second = client.post(f"/apps/{APP}/github/pull-request", json={"title": "v3"}).json()
    assert second["number"] == 2 and second["branch"] != first["branch"]
    assert github.commits[github.refs[second["branch"]]]["parents"] == [github.refs["main"]]
    assert all(name.startswith("labb/") for name in github.ref_writes)


def test_unpushed_changes_keep_the_app_from_updating(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"mine\n"
    assert "aren't on GitHub" in client.post(f"/apps/{APP}/github/update").json()["detail"]
    assert spawner.files["app.py"] == b"mine\n"


def test_a_closed_pull_requests_changes_come_in_the_next_one(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"print('v2')\n"
    client.post(f"/apps/{APP}/github/pull-request", json={"title": "v2"})
    github.pulls[1]["state"] = "closed"
    spawner.files["new.py"] = b"pass\n"
    second = client.post(f"/apps/{APP}/github/pull-request", json={"title": "v2 again"}).json()
    # From main as it was, with everything the app has: the closed one's change too
    assert github.files_at(github.refs[second["branch"]]) == spawner.files
    assert github.commits[github.refs[second["branch"]]]["parents"] == [github.main]


def test_someone_elses_app_isnt_theirs_to_push(person, github, spawner, accounts):
    user, client = person
    imported(client)
    spawner.owner = user["id"]
    other = TestClient(server.app, headers={"Authorization": f"Bearer {accounts['member'][1]}", "Accept": "application/json"})
    assert other.get(f"/apps/{APP}/github").status_code == 400
    assert other.post(f"/apps/{APP}/github/pull-request", json={"title": "x"}).status_code == 400


def test_an_app_without_a_dockerfile_is_set_up_as_picked_and_labbs_files_stay_out_of_pull_requests(person, github, spawner):
    user, client = person
    imported(client)
    del spawner.files["Dockerfile"]
    spawner.files["site/index.html"] = b"<h1>fjalth</h1>"
    spawner.files["site/about/index.html"] = b"about"
    setup = client.get(f"/apps/{APP}/run-setup").json()
    assert setup["dockerfile"] is None and setup["suggested"] == "static" and setup["folders"][:2] == ["site", "site/about"]
    # Bad picks are refused
    assert client.put(f"/apps/{APP}/run-setup", json={"kind": "rust"}).status_code == 400
    assert client.put(f"/apps/{APP}/run-setup", json={"kind": "static", "folder": "../etc"}).status_code == 400
    assert client.put(f"/apps/{APP}/run-setup", json={"kind": "node"}).status_code == 400
    written = client.put(f"/apps/{APP}/run-setup", json={"kind": "static", "folder": "site", "spa": True}).json()
    assert written["written"] == [".labb/Dockerfile", ".labb/Caddyfile"]
    assert b"COPY site /srv" in spawner.files[".labb/Dockerfile"] and b"try_files" in spawner.files[".labb/Caddyfile"]
    assert client.get(f"/apps/{APP}/run-setup").json()["dockerfile"] == ".labb/Dockerfile"
    # labb's own files are never a change, and never pushed
    unpushed = client.get(f"/apps/{APP}/github").json()["unpushed"]
    assert not any(p.startswith(".labb/") for kind in unpushed.values() for p in kind)
    # The project's own .labb/ files (its notes, its settings) are the repository's, and go like any other
    spawner.files[".labb/notes.md"] = b"How the site is built"
    made = client.post(f"/apps/{APP}/github/pull-request", json={"title": "Site"}).json()
    pushed = github.files_at(github.refs[made["branch"]])
    assert ".labb/Dockerfile" not in pushed and ".labb/Caddyfile" not in pushed and pushed[".labb/notes.md"] == b"How the site is built"


def test_a_site_that_builds_to_files_is_built_then_served(person, github, spawner):
    user, client = person
    imported(client)
    del spawner.files["Dockerfile"]
    spawner.files["package.json"] = b'{"scripts": {"build": "next build"}}'
    spawner.files["next.config.ts"] = b"export default { output: 'export' }"
    setup = client.get(f"/apps/{APP}/run-setup").json()
    assert setup["suggested"] == "static" and setup["build"] == "npm run build" and setup["folders"][0] == "out"
    files = github_apps.dockerfile_for("static", "out", spa=False, build="npm run build")
    assert "FROM node:24-alpine AS build" in files[".labb/Dockerfile"] and "RUN npm run build" in files[".labb/Dockerfile"]
    assert "COPY --from=build /app/out /srv" in files[".labb/Dockerfile"]


def test_node_and_python_set_ups_run_their_start_command():
    node = github_apps.dockerfile_for("node", start="npm start", build="npm run build")[".labb/Dockerfile"]
    assert "FROM node:24-alpine" in node and "RUN npm run build" in node and 'CMD ["sh", "-c", "npm start"]' in node
    python = github_apps.dockerfile_for("python", start="uvicorn main:app --host 0.0.0.0 --port $PORT")[".labb/Dockerfile"]
    assert "requirements.txt" in python and '"uvicorn main:app --host 0.0.0.0 --port $PORT"' in python


# --- An app made here, with a private repository of its own ---------------------------------------

def made_here(client, spawner, **body):
    """An app made in labb (not imported), given its own repository"""
    spawner.files = {"backend/main.py": b"print('v1')\n", "frontend/index.html": b"<h1>Shop</h1>\n"}
    assert client.put("/github/token", json={"token": TOKEN}).json() == {"login": "octocat"}
    found = client.get(f"/apps/{APP}/github").json()
    assert found == {"repo": None, "login": "octocat", "via": "token", "name": "my-shop", "legacy": False}
    made = client.post(f"/apps/{APP}/github/repo", json={"name": "shop", **body})
    assert made.status_code == 201, made.text
    return made.json()


def test_an_app_made_here_gets_a_private_repository_with_its_files(person, github, spawner):
    user, client = person
    made = made_here(client, spawner)
    assert made["repo"] == REPO and made["branch"] == "main" and made["files"] == 2
    assert github.new_repo["private"] is True
    # Its files and nothing else (GitHub's README is gone), on top of GitHub's first commit
    assert github.files_at(github.refs["main"]) == spawner.files
    assert github.commits[github.refs["main"]]["parents"] == [github.main]
    found = client.get(f"/apps/{APP}/github").json()
    assert found["own"] is True and found["auto_push"] is True and found["behind"] == 0
    assert found["unpushed"] == {"added": [], "changed": [], "removed": []}
    # Only once
    assert "already" in client.post(f"/apps/{APP}/github/repo", json={}).json()["detail"]


def test_its_changes_are_pushed_to_its_own_main_branch(person, github, spawner):
    user, client = person
    made_here(client, spawner)
    assert "nothing to push" in client.post(f"/apps/{APP}/github/push", json={}).json()["detail"]
    first = github.refs["main"]
    spawner.files["backend/main.py"] = b"print('v2')\n"
    spawner.files["backend/items.py"] = b"pass\n"
    del spawner.files["frontend/index.html"]
    pushed = client.post(f"/apps/{APP}/github/push", json={"message": "Items"}).json()
    assert pushed["branch"] == "main" and pushed["files"] == {"added": 1, "changed": 1, "removed": 1}
    assert github.files_at(github.refs["main"]) == spawner.files
    assert github.commits[github.refs["main"]]["parents"] == [first] and not github.pulls
    assert client.get(f"/apps/{APP}/github").json()["unpushed"] == {"added": [], "changed": [], "removed": []}


def test_a_push_takes_the_versions_since_the_last_as_one_commit(person, github, spawner):
    user, client = person
    made_here(client, spawner)
    # Making the repository pushed the history up to then: nothing of it is left to push
    assert spawner.pushed == spawner.versions[-1]["id"] and client.get(f"/apps/{APP}/github").json()["versions"] == []
    first = github.refs["main"]
    spawner.files["backend/main.py"] = b"print('v2')\n"
    spawner.save("Add a list of items\n\nSession: Items (app-x)")
    spawner.files["backend/items.py"] = b"pass\n"
    spawner.save("Build 3")
    spawner.files["frontend/index.html"] = b"<h1>Shop!</h1>\n"
    found = client.get(f"/apps/{APP}/github").json()
    # What it takes: the versions, and the change not saved yet
    assert [v["message"] for v in found["versions"]] == ["Add a list of items\n\nSession: Items (app-x)", "Build 3"]
    assert found["pending"] == sorted(spawner.files)
    pushed = client.post(f"/apps/{APP}/github/push", json={}).json()
    # One commit, named after the first version that isn't only a build, listing them all
    message = github.commits[github.refs["main"]]["message"]
    assert pushed["title"].startswith("Add a list of items") and pushed["title"].endswith("(and 2 more)")
    assert message.startswith(pushed["title"] + "\n\n3 versions from labb, as one commit:")
    assert "- Build 3 (" in message and "- Changes not saved yet, saved before pushing (" in message
    assert github.commits[github.refs["main"]]["parents"] == [first] and github.files_at(github.refs["main"]) == spawner.files
    # Saved first, and marked as pushed
    assert spawner.pushed == spawner.versions[-1]["id"] and client.get(f"/apps/{APP}/github").json()["versions"] == []


def test_its_own_repository_can_get_a_pull_request_instead(person, github, spawner, monkeypatch):
    user, client = person
    made_here(client, spawner)
    first = github.refs["main"]
    spawner.files["backend/main.py"] = b"print('v2')\n"
    spawner.save("Add a list of items")
    made = client.post(f"/apps/{APP}/github/push", json={"how": "pull_request"}).json()
    assert made["how"] == "pull_request" and made["branch"].startswith("labb/") and github.refs["main"] == first
    pull = github.pulls[made["number"]]
    assert pull["title"] == "Add a list of items" and "1 version from labb, as one commit:" in pull["body"]
    # Not straight to main while it's open; a build doesn't push either
    spawner.files["backend/main.py"] = b"print('v3')\n"
    refused = client.post(f"/apps/{APP}/github/push", json={})
    assert refused.status_code == 400 and "still open" in refused.json()["detail"]
    monkeypatch.setattr(github_apps.threading, "Thread", _Now)
    github_apps.after_build(APP, user["id"], {"ok": True, "app": {"build": 4}})
    assert github.refs["main"] == first
    # Merged, main has what labb pushed: the next push goes straight on from it
    github.merge(made["number"])
    merged = github.refs["main"]
    pushed = client.post(f"/apps/{APP}/github/push", json={"how": "main"}).json()
    assert github.commits[github.refs["main"]]["parents"] == [merged] and pushed["branch"] == "main"
    assert github.files_at(github.refs["main"])["backend/main.py"] == b"print('v3')\n"
    assert client.post(f"/apps/{APP}/github/push", json={"how": "sideways"}).status_code == 422


class _Now:
    """A thread that runs at once, for after_build's push"""

    def __init__(self, target, **_):
        self.target = target

    def start(self):
        self.target()


def test_commits_made_elsewhere_are_never_pushed_over(person, github, spawner):
    user, client = person
    made_here(client, spawner)
    theirs = github.commit({**spawner.files, "README.md": b"theirs"}, [github.refs["main"]])
    github.refs["main"] = theirs
    spawner.files["backend/main.py"] = b"print('v2')\n"
    refused = client.post(f"/apps/{APP}/github/push", json={})
    assert refused.status_code == 400 and "update the app from GitHub" in refused.json()["detail"]
    assert github.refs["main"] == theirs
    # Without changes here, updating takes theirs, and pushing goes on from it
    spawner.files["backend/main.py"] = b"print('v1')\n"
    assert client.get(f"/apps/{APP}/github").json()["behind"] == 1
    assert client.post(f"/apps/{APP}/github/update").json()["base_sha"] == theirs
    assert spawner.files["README.md"] == b"theirs"
    spawner.files["backend/main.py"] = b"print('v3')\n"
    client.post(f"/apps/{APP}/github/push", json={}).raise_for_status()
    assert github.commits[github.refs["main"]]["parents"] == [theirs]


def test_a_good_build_is_pushed_by_itself_unless_turned_off(person, github, spawner, monkeypatch):
    user, client = person
    made_here(client, spawner)

    class Now:
        def __init__(self, target, **_):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(github_apps.threading, "Thread", Now)
    spawner.files["backend/main.py"] = b"print('v2')\n"
    github_apps.after_build(APP, user["id"], {"ok": False, "app": {"build": 2}})
    assert github.files_at(github.refs["main"])["backend/main.py"] == b"print('v1')\n"
    github_apps.after_build(APP, user["id"], {"ok": True, "app": {"build": 3}})
    assert github.files_at(github.refs["main"])["backend/main.py"] == b"print('v2')\n"
    assert github.commits  # "Build 3" is its message
    assert client.put(f"/apps/{APP}/github", json={"auto_push": False}).json() == {"auto_push": False}
    spawner.files["backend/main.py"] = b"print('v3')\n"
    github_apps.after_build(APP, user["id"], {"ok": True, "app": {"build": 4}})
    assert github.files_at(github.refs["main"])["backend/main.py"] == b"print('v2')\n"


def test_an_imported_apps_repository_is_never_pushed_to_directly(person, github, spawner):
    user, client = person
    imported(client)
    spawner.files["app.py"] = b"print('v2')\n"
    assert "pull request" in client.post(f"/apps/{APP}/github/push", json={}).json()["detail"]
    assert client.put(f"/apps/{APP}/github", json={"auto_push": True}).status_code == 400
    assert client.delete(f"/apps/{APP}/github").status_code == 400
    assert github.refs["main"] == github.main and "main" not in github.ref_writes


def test_letting_go_of_its_repository_keeps_it_on_github(person, github, spawner):
    user, client = person
    made_here(client, spawner)
    head = github.refs["main"]
    assert client.delete(f"/apps/{APP}/github").status_code == 204
    assert client.get(f"/apps/{APP}/github").json()["repo"] is None and github.refs["main"] == head


def test_someone_else_cant_make_a_repository_for_an_app(person, github, spawner, accounts):
    user, client = person
    spawner.owner = user["id"]
    other = TestClient(server.app, headers={"Authorization": f"Bearer {accounts['member'][1]}", "Accept": "application/json"})
    other.put("/github/token", json={"token": TOKEN})
    assert other.get(f"/apps/{APP}/github").status_code == 400
    assert other.post(f"/apps/{APP}/github/repo", json={"name": "shop"}).status_code == 400
    assert not github.made


# --- An app made here, connected to a repository the person has already -----------------------------

def connect(client, spawner, repo=REPO, **body):
    spawner.files = {"backend/main.py": b"print('v1')\n", "frontend/index.html": b"<h1>Shop</h1>\n"}
    client.put("/github/token", json={"token": TOKEN}).raise_for_status()
    return client.post(f"/apps/{APP}/github/connect", json={"repo": repo, **body})


def test_an_empty_repository_gets_the_apps_files_and_becomes_its_own(person, github, spawner):
    user, client = person
    github.refs = {}
    made = connect(client, spawner, f"https://github.com/{REPO}")
    assert made.status_code == 201, made.text
    assert made.json()["own"] is True and made.json()["files"] == 2 and made.json()["taken"] == []
    # Its files only (the README labb had to start it with is replaced)
    assert github.files_at(github.refs["main"]) == spawner.files
    found = client.get(f"/apps/{APP}/github").json()
    assert found["own"] is True and found["auto_push"] is True and found["imported"] is False
    spawner.files["backend/main.py"] = b"print('v2')\n"
    client.post(f"/apps/{APP}/github/push", json={}).raise_for_status()
    assert github.files_at(github.refs["main"])["backend/main.py"] == b"print('v2')\n"
    assert "already" in client.post(f"/apps/{APP}/github/connect", json={"repo": REPO}).json()["detail"]


def test_githubs_starter_files_are_taken_into_the_app_so_nothing_on_github_is_lost(person, github, spawner):
    user, client = person
    first = github.commit({"README.md": b"# shop\n", "LICENSE": b"MIT\n", ".gitignore": b"node_modules\n"}, [])
    github.refs = {"main": first}
    made = connect(client, spawner).json()
    assert made["own"] is True and sorted(made["taken"]) == [".gitignore", "LICENSE", "README.md"]
    assert spawner.files["LICENSE"] == b"MIT\n"
    assert github.files_at(github.refs["main"]) == spawner.files
    assert github.commits[github.refs["main"]]["parents"] == [first]
    assert client.get(f"/apps/{APP}/github").json()["unpushed"] == {"added": [], "changed": [], "removed": []}


def test_a_repository_with_code_of_its_own_is_only_linked_and_gets_a_pull_request(person, github, spawner):
    user, client = person
    made = connect(client, spawner).json()
    assert made["own"] is False and made["unpushed"]["removed"] == ["Dockerfile", "app.py", "old.txt"]
    # Nothing written: its main is as it was
    assert github.refs["main"] == github.main and not github.ref_writes
    found = client.get(f"/apps/{APP}/github").json()
    assert found["own"] is False and found["imported"] is False
    assert "pull request" in client.post(f"/apps/{APP}/github/push", json={}).json()["detail"]
    pull = client.post(f"/apps/{APP}/github/pull-request", json={"title": "The app"}).json()
    assert pull["branch"].startswith("labb/") and "main" not in github.ref_writes
    # Made here, so it can be disconnected (an imported app can't)
    assert client.delete(f"/apps/{APP}/github").status_code == 204
    assert client.get(f"/apps/{APP}/github").json()["repo"] is None


def test_a_repository_they_cant_push_to_isnt_connected(person, github, spawner):
    user, client = person
    github.writable = False
    refused = connect(client, spawner)
    assert refused.status_code == 400 and "can't push" in refused.json()["detail"]
    assert client.get(f"/apps/{APP}/github").json()["repo"] is None


def test_the_github_account_connected_in_integrations_is_used_without_a_token(person, github, spawner, monkeypatch):
    user, client = person
    monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    with lock, conn:
        conn.execute("INSERT INTO app_connections (user_id, app, account, scopes, access_token, refresh_token, expires_at, "
                     "status, created_at, updated_at) VALUES (?, 'github', 'octocat', 'repo read:user', ?, NULL, ?, 'ok', ?, ?)",
                     (user["id"], integrations._encrypt(CONNECTED), integrations.NEVER, "2026-12-01", "2026-12-01"))
    assert client.get("/github/token").json() == {"login": "octocat", "via": "integration", "integration": True}
    spawner.files = {"backend/main.py": b"print('v1')\n"}
    assert client.get(f"/apps/{APP}/github").json()["via"] == "integration"
    made = client.post(f"/apps/{APP}/github/repo", json={"name": "shop"})
    assert made.status_code == 201, made.text
    assert github.files_at(github.refs["main"]) == spawner.files
    # A token given for apps comes first
    client.put("/github/token", json={"token": TOKEN}).raise_for_status()
    assert client.get("/github/token").json()["via"] == "token"
