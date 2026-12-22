"""Apps' storage through the spawner, with a stand-in for labb-storage"""

import json

import httpx
import pytest

from labb_spawner import app as spawner
from labb_spawner import storage


class FakeStorage:
    """labb-storage's /_labb API, as much as the spawner uses"""

    def __init__(self):
        self.buckets: dict[str, dict] = {}
        self.files: dict[str, dict[str, list[bytes]]] = {}
        self.keys = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer st"
        if request.url.path == "/_labb/buckets":
            return httpx.Response(200, json=[self.state(name) for name in sorted(self.buckets)])
        parts = request.url.path.removeprefix("/_labb/buckets/").split("/")
        name, rest = parts[0], "/".join(parts[1:])
        method = request.method
        if not rest:
            if method == "PUT":
                body = json.loads(request.content)
                self.buckets.setdefault(name, {"keep_versions": body["keep_versions"], "keep_days": body["keep_days"]})
                self.buckets[name]["max_bytes"] = body["max_mb"] * 1024 * 1024
                self.files.setdefault(name, {})
            elif method == "DELETE":
                self.buckets.pop(name, None)
                self.files.pop(name, None)
                return httpx.Response(204)
            if name not in self.buckets:
                return httpx.Response(404, json={"detail": "No such bucket"})
            if method == "PATCH":
                body = json.loads(request.content)
                if body.get("max_mb"):
                    self.buckets[name]["max_bytes"] = body["max_mb"] * 1024 * 1024
                self.buckets[name].update({k: v for k, v in body.items() if k != "max_mb" and v is not None})
            return httpx.Response(200, json=self.state(name))
        if rest == "keys":
            self.keys += 1
            return httpx.Response(200, json={"bucket": name, "access_key_id": f"AK{self.keys}", "secret_access_key": "sk", "region": "us-east-1"})
        key = request.url.params.get("key")
        if rest == "file" and method == "PUT":
            self.files[name].setdefault(key, []).append(request.content)
            return httpx.Response(200, json={"key": key, "version": str(len(self.files[name][key]))})
        if rest == "file" and method == "GET":
            # Streamed, as the real one answers
            return httpx.Response(200, stream=httpx.ByteStream(self.files[name][key][-1]), headers={"content-type": "text/plain"})
        if rest == "files":
            return httpx.Response(200, json={"prefix": "", "folders": [], "files": [{"key": k} for k in self.files[name]], "next": None})
        if rest == "history":
            return httpx.Response(200, json={"key": key, "versions": [{"version": str(n + 1)} for n in range(len(self.files[name][key]))]})
        if rest == "restore":
            body = json.loads(request.content)
            versions = self.files[name][body["key"]]
            versions.append(versions[int(body["version"]) - 1])
            return httpx.Response(200, json={"key": body["key"], "version": str(len(versions))})
        return httpx.Response(404, json={"detail": "?"})

    def state(self, name: str) -> dict:
        sizes = [sum(map(len, v)) for v in self.files[name].values()]
        return {"name": name, **self.buckets[name], "bytes": sum(sizes), "current_bytes": sum(sizes), "files": len(sizes),
                "versions": sum(len(v) for v in self.files[name].values())}


@pytest.fixture
def fake(monkeypatch):
    found = FakeStorage()
    monkeypatch.setattr(storage, "URL", "http://apps-storage:9000")
    monkeypatch.setattr(storage, "ENDPOINT", "http://apps-storage:9000")
    monkeypatch.setattr(storage, "TOKEN", "st")
    monkeypatch.setattr(storage, "client", httpx.Client(transport=httpx.MockTransport(found)))
    monkeypatch.setattr(storage, "async_transport", httpx.MockTransport(found))
    return found


def made(http, owner="u1"):
    response = http.post("/apps", json={"owner": owner, "name": "A", "starter": "python"})
    assert response.status_code == 201, response.text
    return response.json()


def test_without_the_service_there_is_none(http):
    app = made(http)
    assert http.get(f"/apps/{app['id']}/storage", params={"owner": "u1"}).json() == {"available": False, "enabled": False}
    assert http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"}).status_code == 409


def test_turning_it_on_gives_the_app_its_bucket_and_key(http, docker, fake):
    app = made(http)
    turned = http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    assert turned.status_code == 200, turned.text
    bucket = f"app-{app['id']}"
    assert turned.json()["bucket"] == bucket and turned.json()["app"]["storage"] is True
    assert fake.buckets[bucket]["max_bytes"] == storage.SIZE_LIMIT and fake.buckets[bucket]["keep_versions"] == 20
    env = docker.runs[-1]["environment"]
    assert env["S3_BUCKET"] == bucket and env["AWS_ACCESS_KEY_ID"] == "AK1" and env["AWS_SECRET_ACCESS_KEY"] == "sk"
    assert env["S3_ENDPOINT"] == env["AWS_ENDPOINT_URL_S3"] == "http://apps-storage:9000"
    # Kept encrypted, and never in what the page gets
    assert "sk" not in json.dumps(http.get(f"/apps/{app['id']}/settings", params={"owner": "u1"}).json())
    assert "AK1" not in (spawner.sources.folder(app["id"]) / "settings.json").read_text()
    assert http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"}).status_code == 409
    # Someone else's app is a 404
    assert http.get(f"/apps/{app['id']}/storage", params={"owner": "u2"}).status_code == 404
    # Its AWS_ names are labb's while it has storage; S3_ ones always
    put = lambda name: http.put(f"/apps/{app['id']}/settings", params={"owner": "u1"}, json={"variables": [{"name": name, "value": "x"}]})
    assert put("AWS_ACCESS_KEY_ID").status_code == 400 and put("S3_BUCKET").status_code == 400
    # A changed limit reaches the bucket when it's next looked at
    http.put("/limits", json={"app_storage_mb": 5})
    assert http.get(f"/apps/{app['id']}/storage", params={"owner": "u1"}).json()["limit"] == 5 * 1024 * 1024


def test_its_own_aws_variables_must_go_first(http, fake):
    app = made(http)
    http.put(f"/apps/{app['id']}/settings", params={"owner": "u1"}, json={"variables": [{"name": "AWS_REGION", "value": "eu-west-1"}]})
    refused = http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    assert refused.status_code == 409 and "AWS_REGION" in refused.json()["detail"]


def test_files_history_and_restore(http, fake):
    app = made(http)
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    base, owner = f"/apps/{app['id']}/storage", {"owner": "u1"}
    for text in (b"one", b"two"):
        assert http.put(f"{base}/file", params={**owner, "key": "a.txt"}, content=text).status_code == 200
    assert [f["key"] for f in http.get(f"{base}/files", params=owner).json()["files"]] == ["a.txt"]
    assert len(http.get(f"{base}/history", params={**owner, "key": "a.txt"}).json()["versions"]) == 2
    http.post(f"{base}/restore", params=owner, json={"key": "a.txt", "version": "1"})
    assert http.get(f"{base}/file", params={**owner, "key": "a.txt"}).content == b"one"
    changed = http.patch(base, params=owner, json={"keep_versions": 3, "keep_days": 0}).json()
    assert changed["keep_versions"] == 3 and changed["keep_days"] == 0


def test_removing_it_or_the_app_removes_the_bucket(http, docker, fake):
    app = made(http)
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    assert http.delete(f"/apps/{app['id']}/storage", params={"owner": "u1"}).json()["app"]["storage"] is False
    assert fake.buckets == {} and "S3_BUCKET" not in docker.runs[-1]["environment"]
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    assert http.delete(f"/apps/{app['id']}", params={"owner": "u1"}).status_code == 204
    assert fake.buckets == {}


def test_a_scratch_copy_gets_an_empty_bucket_of_its_own(http, docker, fake):
    app = made(http)
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    [server] = [r for r in docker.runs if r["labels"].get("labb.scratch.part") == "server"]
    assert server["environment"]["S3_BUCKET"] == f"scratch-{copy['id']}"
    assert set(fake.buckets) == {f"app-{app['id']}", f"scratch-{copy['id']}"}
    http.delete(f"/apps/{app['id']}/scratch/{copy['id']}", params={"owner": "u1"})
    assert set(fake.buckets) == {f"app-{app['id']}"}


def test_the_storage_helper_goes_into_the_app(http):
    app = made(http)
    written = http.post(f"/apps/{app['id']}/storage-helper", params={"owner": "u1", "language": "python"})
    assert written.json()["path"] == "backend/storage.py"
    assert "S3_BUCKET" in (spawner.sources.source(app["id"]) / "backend" / "storage.py").read_text()
    # Node's is TypeScript, as the starter's server is; JavaScript for a server from before that
    node = http.post("/apps", json={"owner": "u1", "name": "Js", "starter": "node"}).json()
    written = http.post(f"/apps/{node['id']}/storage-helper", params={"owner": "u1", "language": "node"})
    assert written.json()["path"] == "backend/storage.ts"
    assert "export async function put" in (spawner.sources.source(node["id"]) / "backend" / "storage.ts").read_text()
    http.delete(f"/apps/{node['id']}/files/backend/tsconfig.json", params={"owner": "u1"})
    http.put(f"/apps/{node['id']}/files/backend/server.js", params={"owner": "u1"}, json={"content": "require('./storage');\n"})
    written = http.post(f"/apps/{node['id']}/storage-helper", params={"owner": "u1", "language": "node"})
    assert written.json()["path"] == "backend/storage.js"
    assert "module.exports" in (spawner.sources.source(node["id"]) / "backend" / "storage.js").read_text()
    assert http.post(f"/apps/{app['id']}/storage-helper", params={"owner": "u2", "language": "node"}).status_code == 404
    assert http.post(f"/apps/{app['id']}/storage-helper", params={"owner": "u1", "language": "ruby"}).status_code == 400


def test_admins_see_every_bucket_with_its_app(http, docker, fake):
    app = made(http)
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    http.put(f"/apps/{app['id']}/storage/file", params={"owner": "u1", "key": "a.txt"}, content=b"hello")
    found = http.get("/storage").json()
    assert found["available"] and found["bytes"] == 5 and found["default_bytes"] == storage.SIZE_LIMIT
    [bucket] = found["buckets"]
    assert bucket["kind"] == "app" and bucket["files"] == 1 and bucket["own_size"] is False
    assert bucket["app"] == {"id": app["id"], "name": "A", "owner": "u1"}
    assert [f["key"] for f in http.get(f"/storage/buckets/app-{app['id']}/files").json()["files"]] == ["a.txt"]
    assert http.get(f"/storage/buckets/app-{app['id']}/file", params={"key": "a.txt"}).content == b"hello"
    assert http.get("/storage/buckets/nope-nope/files").status_code == 404
    assert http.get("/storage/buckets/..%2Fx/files").status_code == 404


def test_an_admins_own_bucket(http, fake):
    made_bucket = http.post("/storage/buckets", json={"name": "team-files", "max_mb": 50, "keep_versions": 3})
    assert made_bucket.status_code == 200, made_bucket.text
    body = made_bucket.json()
    assert body["kind"] == "shared" and body["own_size"] and body["key"]["access_key_id"] == "AK1"
    assert body["endpoint"] == "http://apps-storage:9000"
    assert fake.buckets["team-files"]["max_bytes"] == 50 * 1024 * 1024 and fake.buckets["team-files"]["keep_versions"] == 3
    # Its size stays its own when it's looked at, not the server's
    assert http.get("/storage/buckets/team-files").json()["max_bytes"] == 50 * 1024 * 1024
    assert http.post("/storage/buckets", json={"name": "team-files"}).status_code == 409
    for bad in ("app-x1y", "scratch-abc", "Upper", "a", "-ab", "ab--cd"):
        assert http.post("/storage/buckets", json={"name": bad}).status_code in (400, 422), bad
    changed = http.patch("/storage/buckets/team-files", json={"max_mb": 80, "keep_days": 7}).json()
    assert changed["max_bytes"] == 80 * 1024 * 1024 and changed["keep_days"] == 7
    assert http.patch("/storage/buckets/team-files", json={"max_mb": 0}).status_code == 400
    assert http.post("/storage/buckets/team-files/keys").json()["key"]["access_key_id"] == "AK2"
    assert http.delete("/storage/buckets/team-files").json()["removed"]
    assert "team-files" not in fake.buckets and "team-files" not in storage.sizes()


def test_a_bucket_that_wasnt_made_keeps_no_size(http, fake, monkeypatch):
    def refused(*args, **kwargs):
        raise storage.StorageError(507, "The disk is full")
    monkeypatch.setattr(storage, "create", refused)
    assert http.post("/storage/buckets", json={"name": "team-files", "max_mb": 50}).status_code == 507
    assert "team-files" not in storage.sizes()


def test_an_admin_resizing_an_apps_bucket_or_giving_it_a_new_key(http, docker, fake):
    app = made(http)
    http.post(f"/apps/{app['id']}/storage", params={"owner": "u1"})
    name = f"app-{app['id']}"
    assert http.patch(f"/storage/buckets/{name}", json={"max_mb": 7}).json()["max_bytes"] == 7 * 1024 * 1024
    # The app's own page doesn't put it back to the server's size
    assert http.get(f"/apps/{app['id']}/storage", params={"owner": "u1"}).json()["limit"] == 7 * 1024 * 1024
    assert http.patch(f"/storage/buckets/{name}", json={"max_mb": 0}).json()["max_bytes"] == storage.SIZE_LIMIT
    # A new key goes to the app, never to the admin, and the app starts again with it
    answer = http.post(f"/storage/buckets/{name}/keys").json()
    assert answer == {"bucket": name, "to_app": app["id"]}
    assert docker.runs[-1]["environment"]["AWS_ACCESS_KEY_ID"] == "AK2"
    # Removing it is removing the app's storage
    assert http.delete(f"/storage/buckets/{name}").json() == {"bucket": name, "removed": True, "app": app["id"]}
    assert http.get(f"/apps/{app['id']}/storage", params={"owner": "u1"}).json()["enabled"] is False
    assert "AWS_ACCESS_KEY_ID" not in docker.runs[-1]["environment"]
