"""Storage for admins (server/storage_admin.py, storage_admin_routes.py, storage_tools.py, storage_mcp.py, tools/storage_admin.py): every bucket on
the page, the same as tools in admins' chats only, and as an MCP server that takes only admins' keys."""

import json

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from labb import tools
from labb.server import apps, storage_tools
from labb.tools import storage_admin as toolset

APP = "0123456789ab"


@pytest.fixture
def spawner(monkeypatch, accounts):
    """A stand-in for the spawner's storage routes: what it was asked, and its buckets"""
    calls = []
    buckets = {f"app-{APP}": {"name": f"app-{APP}", "kind": "app", "max_bytes": 1024 ** 3, "bytes": 2048, "current_bytes": 1024,
                              "files": 1, "versions": 2, "keep_versions": 20, "keep_days": 30, "own_size": False,
                              "app": {"id": APP, "name": "Photos", "owner": accounts["member"][0]["id"]}}}

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["authorization"] == "Bearer secret"
        parts = request.url.path.strip("/").split("/")
        if parts == ["storage"]:
            return httpx.Response(200, json={"available": True, "endpoint": "http://apps-storage:9000", "default_bytes": 1024 ** 3,
                                             "bytes": sum(b["bytes"] for b in buckets.values()), "buckets": list(buckets.values())})
        if parts == ["storage", "buckets"] and request.method == "POST":
            body = json.loads(request.content)
            made = {"name": body["name"], "kind": "shared", "max_bytes": (body["max_mb"] or 1024) * 1024 ** 2, "bytes": 0,
                    "current_bytes": 0, "files": 0, "versions": 0, "keep_versions": body["keep_versions"] or 20,
                    "keep_days": body["keep_days"] if body["keep_days"] is not None else 30, "own_size": True, "app": None}
            buckets[body["name"]] = made
            return httpx.Response(200, json={**made, "endpoint": "http://apps-storage:9000",
                                             "key": {"access_key_id": "AK1", "secret_access_key": "sk"}})
        name = parts[2]
        if name not in buckets:
            return httpx.Response(404, json={"detail": "No such bucket"})
        rest = parts[3:]
        if not rest and request.method == "GET":
            return httpx.Response(200, json=buckets[name])
        if not rest and request.method == "PATCH":
            body = json.loads(request.content)
            if body["max_mb"]:
                buckets[name]["max_bytes"] = body["max_mb"] * 1024 ** 2
            buckets[name].update({k: v for k, v in body.items() if k != "max_mb" and v is not None})
            return httpx.Response(200, json=buckets[name])
        if not rest and request.method == "DELETE":
            del buckets[name]
            return httpx.Response(200, json={"bucket": name, "removed": True})
        if rest == ["keys"]:
            return httpx.Response(200, json={"bucket": name, "to_app": APP})
        if rest == ["files"]:
            return httpx.Response(200, json={"prefix": "", "folders": [], "files": [{"key": "page.html", "size": 5}], "next": None})
        if rest == ["file"] and request.method == "GET":
            return httpx.Response(200, stream=httpx.ByteStream(b"<script>alert(1)</script>"), headers={"content-type": "text/html"})
        return httpx.Response(404, json={"detail": "?"})

    monkeypatch.setattr(apps, "SPAWNER_URL", "http://spawner:4100")
    monkeypatch.setattr(apps, "SPAWNER_TOKEN", "secret")
    monkeypatch.setattr(apps, "client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    # apps.call's, as the app tools' tests do it
    monkeypatch.setattr(httpx, "request", httpx.Client(transport=httpx.MockTransport(handle)).request)
    monkeypatch.setattr(toolset, "backend", storage_tools.Backend())
    return calls, buckets


def as_member(accounts):
    from labb.server import app as server
    return TestClient(server.app, headers={"Authorization": f"Bearer {accounts['member'][1]}"})


def test_admins_see_every_bucket_with_its_owner(client, accounts, spawner):
    found = client.get("/admin/storage").json()
    [bucket] = found["buckets"]
    assert bucket["app"]["owner_name"] == "bob" and found["bytes"] == 2048
    assert as_member(accounts).get("/admin/storage").status_code == 403
    assert as_member(accounts).get(f"/admin/storage/buckets/app-{APP}/files").status_code == 403


def test_making_changing_and_removing_a_bucket(client, spawner):
    calls, buckets = spawner
    made = client.post("/admin/storage/buckets", json={"name": "team-files", "max_mb": 50})
    assert made.status_code == 200 and made.json()["key"]["secret_access_key"] == "sk"
    changed = client.patch("/admin/storage/buckets/team-files", json={"keep_days": 7}).json()
    assert changed["keep_days"] == 7
    assert client.post(f"/admin/storage/buckets/app-{APP}/keys").json() == {"bucket": f"app-{APP}", "to_app": APP}
    assert client.delete("/admin/storage/buckets/team-files").json()["removed"] and "team-files" not in buckets
    assert client.get("/admin/storage/buckets/team-files").status_code == 404
    # A name that can't be a bucket never reaches the spawner
    before = len(calls)
    for bad in ("Upper", "a", "x..y", "-ab"):
        assert client.get(f"/admin/storage/buckets/{bad}/files").status_code == 404
    assert len(calls) == before


def test_a_download_is_always_an_attachment(client, spawner):
    got = client.get(f"/admin/storage/buckets/app-{APP}/download", params={"key": "page.html"})
    assert got.status_code == 200 and got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"].startswith("attachment") and got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]


def test_the_tools_are_offered_to_admins_only(spawner):
    offered = lambda **configurable: tools.offered_for({"configurable": configurable}) or frozenset()
    assert "storage_admin" in offered(admin=True, user_id="u")
    assert "storage_admin" not in offered(admin=False, user_id="u")
    assert "storage_admin" not in offered(user_id="u")
    # Not an agent's, nor in an app's chat
    assert "storage_admin" not in offered(admin=True, agent={"toolsets": ["storage_admin"]})
    assert "storage_admin" not in offered(admin=True, app={"id": APP})


def test_each_call_checks_the_user_is_an_admin(accounts, spawner):
    admin, member = accounts["admin"][0]["id"], accounts["member"][0]["id"]
    run = lambda tool, args, **configurable: tool.invoke(args, config={"configurable": configurable})
    # Reading runs at once
    listed = json.loads(run(toolset.list_storage_buckets, {}, admin=True, user_id=admin))
    assert listed["buckets"][0]["owner"] == "bob" and listed["buckets"][0]["used"] == "2.0 KB" and listed["buckets"][0]["used_bytes"] == 2048
    # A run that says it's an admin's isn't enough: the server looks the user up
    assert "only admins" in run(toolset.list_storage_buckets, {}, admin=True, user_id=member)
    assert "only admins" in run(toolset.list_storage_buckets, {}, user_id=admin)
    # Changing asks first, and nothing runs where nobody can be asked
    asked = []
    yes = lambda text, names, *rest: asked.append(names) or "yes"
    made = json.loads(run(toolset.create_storage_bucket, {"name": "reports", "max_mb": 10}, admin=True, user_id=admin, approve=yes))
    assert asked == [["create_storage_bucket"]] and made["key"]["access_key_id"] == "AK1" and made["limit_mb"] == 10.0
    assert run(toolset.delete_storage_bucket, {"bucket": "reports"}, admin=True, user_id=admin).startswith("Not run")
    no = lambda *args: ("no", "keep it")
    assert "keep it" in run(toolset.delete_storage_bucket, {"bucket": "reports"}, admin=True, user_id=admin, approve=no)
    assert "Error: No such bucket" in run(toolset.list_bucket_files, {"bucket": "nope-nope"}, admin=True, user_id=admin)


def _mcp(key: str, work):
    """`work(session)` with the MCP SDK's own client, against the server in this process"""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from labb.server import app as server

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(transport=httpx.ASGITransport(server.app), headers=headers, timeout=timeout, auth=auth)

    async def go():
        async with streamablehttp_client("http://labb.test/mcp/storage", headers={"Authorization": f"Bearer {key}"},
                                         httpx_client_factory=factory) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await work(session)

    return anyio.run(go)


def test_the_mcp_server_with_the_sdks_client(accounts, spawner):
    async def work(session):
        listed = await session.list_tools()
        called = await session.call_tool("list_storage_buckets", {})
        made = await session.call_tool("create_storage_bucket", {"name": "from-mcp", "keep_versions": 3})
        refused = await session.call_tool("list_bucket_files", {"bucket": "nope-nope"})
        return listed, called, made, refused

    listed, called, made, refused = _mcp(accounts["admin"][1], work)
    by_name = {tool.name: tool for tool in listed.tools}
    assert set(by_name) == {tool.name for tool in toolset.TOOLS}
    assert by_name["list_storage_buckets"].annotations.readOnlyHint is True
    assert by_name["delete_storage_bucket"].annotations.destructiveHint is True
    assert "bucket" in by_name["delete_storage_bucket"].inputSchema["properties"]
    assert "config" not in by_name["delete_storage_bucket"].inputSchema["properties"]
    assert json.loads(called.content[0].text)["buckets"][0]["bucket"] == f"app-{APP}" and not called.isError
    assert json.loads(made.content[0].text)["bucket"] == "from-mcp" and "from-mcp" in spawner[1]
    assert refused.isError and "No such bucket" in refused.content[0].text


def test_the_mcp_server_takes_only_admins_keys(client, accounts, spawner):
    from labb.server import app as server
    plain = TestClient(server.app)
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert plain.post("/mcp/storage", json=ping).status_code == 401
    assert plain.post("/mcp/storage", json=ping, headers={"Authorization": "Bearer lb_nope"}).status_code == 401
    assert as_member(accounts).post("/mcp/storage", json=ping).status_code == 403
    assert client.post("/mcp/storage", json=ping).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    # A notification gets no answer, an unknown method an error
    assert client.post("/mcp/storage", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert client.post("/mcp/storage", json={"jsonrpc": "2.0", "id": 2, "method": "nope"}).json()["error"]["code"] == -32601
    assert client.get("/mcp/storage").status_code == 405
